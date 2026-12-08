# -*- coding: utf-8 -*-
"""Синхронный REST/WS-клиент Carrot Broadcast + Excel-импорт (один модуль)."""

from __future__ import annotations

import base64
import io
import os
import re
import threading
import time
import uuid
from concurrent.futures import ThreadPoolExecutor, as_completed
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable, Optional, Union
from urllib.parse import quote, urlencode, urlparse

import requests
import websocket
import xlrd
from openpyxl import load_workbook
from xlrd.biffh import XLRDError


# ===== errors =====
ERROR_NAMES: dict[int, str] = {
    0: "Success",
    1: "CommonError",
    2: "FileUploadingError",
    31: "NoEngines",
    32: "NoContent",
    41: "InUse",
    42: "AlreadyExists",
    43: "NameError",
    44: "NotFound",
    45: "InvalidState",
    46: "InvalidValue",
    99: "Unknown",
}

# Понятные тексты для UI (без номеров errorCode).
ERROR_MESSAGES: dict[int, str] = {
    1: "Carrot не смог выполнить действие",
    2: "Не удалось загрузить файл в Carrot",
    31: "Нет доступных движков Carrot",
    32: "У шаблона нет содержимого",
    41: "Объект сейчас используется и его нельзя изменить",
    42: "Такой объект уже есть",
    43: "Некорректное имя",
    44: "Объект не найден",
    45: "Недопустимое состояние объекта",
    46: "Некорректное значение",
    99: "Неизвестная ошибка Carrot",
}


class CarrotError(Exception):
    """Доменная или транспортная ошибка Carrot API."""

    def __init__(
        self,
        message: str,
        *,
        http_status: Optional[int] = None,
        error_code: Optional[int] = None,
        description: Optional[str] = None,
        url: Optional[str] = None,
        code: Optional[str] = None,
        **_: Any,
    ) -> None:
        super().__init__(message)
        self.http_status = http_status
        self.error_code = error_code
        self.description = description
        self.url = url
        self.code = code

# ===== util =====
# Корневая папка медиабиблиотеки Carrot (типичный GUID инсталляции).
MEDIA_ROOT_FOLDER_ID = "5535E4A7-94EE-45AD-A27B-9AFC737597B2"
MEDIA_EMPTY_FOLDER_ID = "00000000-0000-0000-0000-000000000000"
MEDIA_MAX_FOLDERS = 250

_XML_ESCAPE = (
    ("&", "&amp;"),
    ("<", "&lt;"),
    (">", "&gt;"),
    ('"', "&quot;"),
    ("'", "&apos;"),
)

_CARROT_HEX = re.compile(r"_x([0-9A-Fa-f]{4})_")


def normalize_base_url(url: str) -> str:
    """Убрать хвостовые слэши; localhost → 127.0.0.1 (IPv4)."""
    s = re.sub(r"/+$", "", str(url))
    return re.sub(r"^(https?://)localhost\b", r"\g<1>127.0.0.1", s, flags=re.I)


def decode_carrot_text(s: Optional[str]) -> str:
    """Декодировать _x0020_-последовательности Carrot в обычный текст."""
    return _CARROT_HEX.sub(
        lambda m: chr(int(m.group(1), 16)),
        "" if s is None else str(s),
    )


def xml_escape(s: object) -> str:
    """Экранировать спецсимволы XML."""
    out = str(s)
    for src, dst in _XML_ESCAPE:
        out = out.replace(src, dst)
    return out


def xml_field(block: str, name: str) -> Optional[str]:
    """Извлечь значение XML-поля по имени тега или атрибута."""
    tag = re.escape(str(name))
    el = re.search(rf"<{tag}[^>]*>([^<]*)</{tag}>", block, re.I)
    if el:
        return el.group(1)
    attr = re.search(rf'\b{tag}\s*=\s*"([^"]*)"', block, re.I)
    return attr.group(1) if attr else None


def default_ws_url_from_base(base_url: str, port: int = 24710) -> Optional[str]:
    """Построить ws(s)://host:port из REST baseUrl."""
    try:
        u = urlparse(base_url)
        if not u.hostname:
            return None
        proto = "wss:" if u.scheme == "https" else "ws:"
        return f"{proto}//{u.hostname}:{port}"
    except Exception:
        return None

# ===== ws =====

def _bool_attr(v: Any) -> str:
    if v is True or v == "true" or v == "True":
        return "true"
    if v is False or v == "false" or v == "False":
        return "false"
    return "true" if v else "false"


def variable_to_xml(v: dict[str, Any]) -> str:
    """Сериализовать переменную события в XML-атрибуты Variable."""
    return (
        "<Variable"
        f' Id="{xml_escape(v.get("id") or "")}"'
        f' Name="{xml_escape(v.get("name") or "")}"'
        f' Type="{xml_escape(v.get("type") or "Text")}"'
        f' Value="{xml_escape("" if v.get("value") is None else v["value"])}"'
        f' FieldId="{xml_escape(v.get("fieldId") or "")}"'
        f' ResetMedia="{_bool_attr(True if v.get("resetMedia") is None else v["resetMedia"])}"'
        f' UseTimecode="{_bool_attr(False if v.get("useTimecode") is None else v["useTimecode"])}"'
        f' Loop="{_bool_attr(False if v.get("loop") is None else v["loop"])}"'
        f' Locked="{_bool_attr(False if v.get("locked") is None else v["locked"])}"'
        f' DefaultValue="{xml_escape("" if v.get("defaultValue") is None else v["defaultValue"])}"'
        f' MinValue="{xml_escape("" if v.get("minValue") is None else v["minValue"])}"'
        f' MaxValue="{xml_escape("" if v.get("maxValue") is None else v["maxValue"])}"'
        f' UseDataVars="{_bool_attr(False if v.get("useDataVars") is None else v["useDataVars"])}"'
        " />"
    )


def event_create_to_xml(event: dict[str, Any], message_id: int) -> str:
    """Собрать команду CreateEventInDB (AppName ticker-web / Playlists)."""
    vars_xml = "".join(variable_to_xml(v) for v in (event.get("variables") or []))
    ext = event.get("externalId")
    if ext is not None and str(ext).strip() != "":
        external_id = str(ext).strip()
    else:
        external_id = event["id"]
    tti = event.get("templateTypeInt")
    if tti is None:
        tti = 1
    return (
        f'<Command CmdGroup="Playlists" CmdName="CreateEventInDB" MessageId="{message_id}">'
        "<Event>"
        f"<Id>{xml_escape(event['id'])}</Id>"
        f"<Name>{xml_escape(event.get('name') or '')}</Name>"
        "<Created>01.01.0001 0:00:00</Created>"
        "<Changed>01.01.0001 0:00:00</Changed>"
        f"<ExternalId>{xml_escape(external_id)}</ExternalId>"
        f"<TemplateId>{xml_escape(event['templateId'])}</TemplateId>"
        f"<ContentId>{xml_escape(event.get('contentId') or '')}</ContentId>"
        f"<TemplateTypeInt>{xml_escape(tti)}</TemplateTypeInt>"
        f"<State>{xml_escape(event.get('state') or 'IN')}</State>"
        f"<Comment>{xml_escape(event.get('comment') or '')}</Comment>"
        f"<Variables>{vars_xml}</Variables>"
        "</Event></Command>"
    )


class _WsSession:
    """Минимальная обёртка синхронного WebSocket с ожиданием результата."""

    def __init__(self, ws_url: str, timeout_ms: int) -> None:
        self.ws_url = ws_url
        self.timeout_s = timeout_ms / 1000.0
        self.session_id = str(uuid.uuid4())
        self.msg_id = 1
        self.stage = "wait-client-id"
        self._result: Any = None
        self._error: Optional[BaseException] = None
        self._done = threading.Event()
        self._ws: Optional[websocket.WebSocketApp] = None

    def next_id(self) -> int:
        mid = self.msg_id
        self.msg_id += 1
        return mid

    def send(self, xml: str) -> None:
        assert self._ws is not None
        self._ws.send(xml)

    def finish_ok(self, value: Any) -> None:
        if self._done.is_set():
            return
        self._result = value
        self._done.set()
        try:
            if self._ws:
                self._ws.close()
        except Exception:
            pass

    def finish_err(self, err: BaseException) -> None:
        if self._done.is_set():
            return
        self._error = err
        self._done.set()
        try:
            if self._ws:
                self._ws.close()
        except Exception:
            pass

    def handle_heartbeat(self, text: str) -> bool:
        if re.search(r'CmdGroup="HeartBeat"', text) and not re.search(r"MessageId=", text):
            self.send(
                '<Command CmdGroup="HeartBeat" MessageId="-1">'
                f"<SessionId>{self.session_id}</SessionId></Command>"
            )
            return True
        return False

    def send_handshake_login(self, login: str, password: str) -> None:
        self.stage = "login"
        self.send(
            f'<Command CmdGroup="HandShake" MessageId="{self.next_id()}">'
            f"<AppName>ticker-web</AppName>"
            f"<SessionID>{self.session_id}</SessionID></Command>"
        )
        self.send(
            f'<Command CmdGroup="Users" CmdName="LoginUnsecure" MessageId="{self.next_id()}">'
            f"<UserName>{xml_escape(login)}</UserName>"
            f"<PassWord>{xml_escape(password)}</PassWord></Command>"
        )

    def run(self, on_message: Callable[[str], None], error_hint: str) -> Any:
        def _on_message(_ws: Any, message: Any) -> None:
            text = str(message or "")
            if self.handle_heartbeat(text):
                return
            try:
                on_message(text)
            except BaseException as exc:
                self.finish_err(exc)

        def _on_error(_ws: Any, _err: Any) -> None:
            self.finish_err(
                CarrotError(
                    f"Ошибка WebSocket-соединения [{self.ws_url}]. {error_hint}",
                    url=self.ws_url,
                )
            )

        def _on_close(_ws: Any, *_args: Any) -> None:
            if not self._done.is_set():
                self.finish_err(
                    CarrotError(
                        f"WebSocket закрыт до завершения (stage={self.stage}, url={self.ws_url})"
                    )
                )

        def _on_open(_ws: Any) -> None:
            pass

        self._ws = websocket.WebSocketApp(
            self.ws_url,
            on_message=_on_message,
            on_error=_on_error,
            on_close=_on_close,
            on_open=_on_open,
        )

        def _run() -> None:
            try:
                self._ws.run_forever()
            except Exception as exc:
                self.finish_err(
                    CarrotError(f"Не удалось открыть WebSocket: {exc}", url=self.ws_url)
                )

        t = threading.Thread(target=_run, daemon=True)
        t.start()
        if not self._done.wait(timeout=self.timeout_s):
            self.finish_err(
                CarrotError(
                    f"Таймаут WebSocket (stage={self.stage}, url={self.ws_url})"
                )
            )
            try:
                if self._ws:
                    self._ws.close()
            except Exception:
                pass
        t.join(timeout=2.0)
        if self._error is not None:
            raise self._error
        return self._result


def delete_event_via_ws(
    ws_url: str,
    login: str,
    password: str,
    event_id: str,
    timeout_ms: int = 15000,
) -> dict[str, Any]:
    """Удалить событие через WS RemoveEventFromDB (порт 24710)."""
    if not ws_url:
        raise CarrotError(
            "Не задан WebSocket URL (CARROT_WS_URL или хост из CARROT_BASE_URL)"
        )
    if not login or not password:
        raise ValueError("login/password обязательны для WS-удаления")

    sess = _WsSession(ws_url, max(timeout_ms, 15000))

    def on_message(text: str) -> None:
        if sess.stage == "wait-client-id" and re.search(r'CmdGroup="ClientID"', text):
            sess.send_handshake_login(login, password)
            return

        if sess.stage == "login":
            if re.search(r'CmdName="LoginError"', text):
                m = re.search(r"<Message>([\s\S]*?)</Message>", text)
                raise CarrotError(
                    "WS LoginError: " + (m.group(1) if m else "неверный логин/пароль")
                )
            if re.search(r'CmdName="LoginOk"', text):
                sess.stage = "remove"
                sess.send(
                    f'<Command CmdGroup="Playlists" CmdName="RemoveEventFromDB" '
                    f'MessageId="{sess.next_id()}">'
                    f"<EventId>{xml_escape(event_id)}</EventId></Command>"
                )
                return

        if sess.stage == "remove":
            if re.search(r'CmdName="EventRemovedFromDB"', text):
                sess.finish_ok({"deleted": event_id, "via": "websocket"})
                return
            if re.search(r'CmdName="[^"]*Error[^"]*"', text) or re.search(
                r'CmdGroup="Error"', text
            ):
                m = re.search(r"<Message>([\s\S]*?)</Message>", text) or re.search(
                    r"<Description>([\s\S]*?)</Description>", text
                )
                raw = decode_carrot_text(m.group(1) if m else text[:220])
                if _looks_like_in_use(raw):
                    raise CarrotError(
                        "Ивент сейчас используется в Carrot и его нельзя удалить. "
                        "Если он в эфире (Active) — сначала снимите с эфира. "
                        "Если в Ready — выгрузите и повторите удаление.",
                        error_code=41,
                        description=(
                            "Ивент сейчас используется в Carrot и его нельзя удалить. "
                            "Если он в эфире (Active) — сначала снимите с эфира. "
                            "Если в Ready — выгрузите и повторите удаление."
                        ),
                    )
                raise CarrotError(
                    "Не удалось удалить ивент"
                    + (f": {raw}" if raw and len(raw) < 160 else ""),
                    description="Не удалось удалить ивент",
                )

    return sess.run(
        on_message,
        "Порт 24710 должен быть доступен с этой машины.",
    )


def create_events_via_ws(
    ws_url: str,
    login: str,
    password: str,
    events: list[dict[str, Any]],
    timeout_ms: int = 20000,
) -> list[dict[str, Any]]:
    """Создать события через WS CreateEventInDB (порт 24710)."""
    if not events:
        return []
    if not ws_url:
        raise CarrotError(
            "Не задан WebSocket URL (CARROT_WS_URL или хост из CARROT_BASE_URL)"
        )
    if not login or not password:
        raise ValueError("login/password обязательны для WS-создания")

    timeout = max(timeout_ms, 20000)
    sess = _WsSession(ws_url, timeout)
    created: list[dict[str, Any]] = []
    index = {"i": 0}

    def send_next() -> None:
        if index["i"] >= len(events):
            sess.finish_ok(created)
            return
        sess.stage = "create"
        ev = events[index["i"]]
        sess.send(event_create_to_xml(ev, sess.next_id()))

    def on_message(text: str) -> None:
        if sess.stage == "wait-client-id" and re.search(r'CmdGroup="ClientID"', text):
            sess.send_handshake_login(login, password)
            return

        if sess.stage == "login":
            if re.search(r'CmdName="LoginError"', text):
                m = re.search(r"<Message>([\s\S]*?)</Message>", text)
                raise CarrotError(
                    "WS LoginError: " + (m.group(1) if m else "неверный логин/пароль")
                )
            if re.search(r'CmdName="LoginOk"', text):
                send_next()
                return

        if sess.stage == "create":
            if re.search(r'CmdName="EventAdded"', text):
                cur = events[index["i"]]
                created.append(
                    {"id": cur["id"], "name": cur.get("name"), "via": "websocket"}
                )
                index["i"] += 1
                send_next()
                return
            if (
                re.search(r'CmdName="[^"]*Error[^"]*"', text)
                or re.search(r'CmdGroup="Error"', text)
                or re.search(r"already_x0020_exists|already exists", text, re.I)
            ):
                m = (
                    re.search(r"<Message>([\s\S]*?)</Message>", text)
                    or re.search(r"<Description>([\s\S]*?)</Description>", text)
                    or re.search(r'CmdName="([^"]+)"', text)
                )
                cur = events[index["i"]] if index["i"] < len(events) else {}
                raw_msg = m.group(1) if m else text[:260]
                msg = decode_carrot_text(raw_msg)
                already = _looks_like_duplicate(msg)
                if already:
                    nice = (
                        f"Не удалось создать «{cur.get('name') or '?'}»: "
                        "такой External id уже используется. "
                        "Укажи уникальный идентификатор."
                    )
                    raise CarrotError(nice, error_code=42, description=nice)
                nice = f"Не удалось создать «{cur.get('name') or '?'}»"
                if msg and len(msg) < 160 and not re.search(r"http\s*\d|errorcode", msg, re.I):
                    nice = f"{nice}: {msg}"
                raise CarrotError(nice, description=nice)

    return sess.run(
        on_message,
        "Порт 24710 должен быть доступен с этой машины.",
    )


def list_media_via_ws(
    ws_url: str,
    login: str,
    password: str,
    *,
    folder_id: Optional[str] = None,
    deep: bool = True,
    timeout_ms: int = 45000,
) -> list[dict[str, Any]]:
    """
    Список медиа через WS MediaAssetLibrary/GetAssetFolder (порт 24712).

    Только HandShake — без LoginUnsecure (на 24712 даёт Unknown Command Group).
    login/password проверяются как в JS, но в XML не отправляются.
    """
    if not ws_url:
        raise CarrotError(
            "Не задан WebSocket URL для медиа (CARROT_WS_FILE_URL, порт 24712)"
        )
    if not login or not password:
        raise ValueError("login/password обязательны для WS-медиа")

    preferred_root = folder_id or MEDIA_ROOT_FOLDER_ID
    seed_roots: list[str] = []
    for fid in (preferred_root, MEDIA_EMPTY_FOLDER_ID, MEDIA_ROOT_FOLDER_ID):
        if fid and fid not in seed_roots:
            seed_roots.append(fid)

    sess = _WsSession(ws_url, max(timeout_ms, 45000))
    assets: list[dict[str, Any]] = []
    seen: dict[str, bool] = {}
    pending_folders = list(seed_roots)
    fetched_folders: dict[str, bool] = {}
    folders_queued = len(seed_roots)

    def finish_ok() -> None:
        assets.sort(key=lambda a: str(a.get("name") or "").casefold())
        sess.finish_ok(assets)

    def queue_folder(fid: Optional[str]) -> None:
        nonlocal folders_queued
        if (
            not fid
            or not deep
            or fetched_folders.get(fid)
            or fid in pending_folders
        ):
            return
        if folders_queued >= MEDIA_MAX_FOLDERS:
            return
        folders_queued += 1
        pending_folders.append(fid)

    def request_next_folder() -> None:
        while pending_folders:
            fid = pending_folders.pop(0)
            if not fid or fetched_folders.get(fid):
                continue
            fetched_folders[fid] = True
            sess.stage = "media"
            sess.send(
                f'<Command CmdGroup="MediaAssetLibrary" CmdName="GetAssetFolder" '
                f'MessageId="{sess.next_id()}">'
                f"<FolderID>{xml_escape(fid)}</FolderID></Command>"
            )
            return
        finish_ok()

    def parse_folder_xml(text: str) -> None:
        folder_re = re.compile(
            r"<Folder(\s[^>]*)?/>|<Folder(\s[^>]*)?>([\s\S]*?)</Folder>", re.I
        )
        asset_re = re.compile(
            r"<Asset(\s[^>]*)?/>|<Asset(\s[^>]*)?>([\s\S]*?)</Asset>", re.I
        )
        for m in folder_re.finditer(text):
            block = (m.group(1) or "") + (m.group(2) or "") + (m.group(3) or "")
            fid = (
                xml_field(block, "ID")
                or xml_field(block, "FolderID")
                or xml_field(block, "FolderId")
            )
            if fid:
                queue_folder(fid)
        for m in asset_re.finditer(text):
            block = (m.group(1) or "") + (m.group(2) or "") + (m.group(3) or "")
            aid = (
                xml_field(block, "ID")
                or xml_field(block, "AssetId")
                or xml_field(block, "AssetID")
            )
            if not aid or seen.get(aid):
                continue
            name = xml_field(block, "Name")
            type_raw = xml_field(block, "AssetTypeInt")
            parent_id = (
                xml_field(block, "ParentID") or xml_field(block, "ParentId") or ""
            )
            seen[aid] = True
            assets.append(
                {
                    "id": aid,
                    "name": decode_carrot_text(
                        name if name is not None and name != "" else aid
                    ),
                    "assetTypeInt": (
                        int(type_raw) if type_raw is not None and type_raw != "" else None
                    ),
                    "parentId": parent_id or "",
                }
            )

    def on_message(text: str) -> None:
        if sess.stage == "wait-client-id" and re.search(r'CmdGroup="ClientID"', text):
            # Файловый канал (24712): HandShake без LoginUnsecure.
            sess.stage = "handshake"
            sess.send(
                f'<Command CmdGroup="HandShake" MessageId="{sess.next_id()}">'
                f"<AppName>ticker-web</AppName>"
                f"<SessionID>{sess.session_id}</SessionID></Command>"
            )
            return

        if sess.stage == "handshake":
            if re.search(r"Unknown Command Group", text, re.I):
                raise CarrotError(
                    f"WS ошибка медиа: Unknown Command Group на {ws_url}. "
                    "Нужен порт 24712 (CARROT_WS_FILE_URL), не 24710."
                )
            sess.stage = "media"
            if re.search(r'CmdGroup="MediaAssetLibrary"', text) or re.search(
                r"FolderStructure|<Asset[\s>]|<Folder[\s>]", text, re.I
            ):
                parse_folder_xml(text)
            request_next_folder()
            return

        if sess.stage == "media":
            if re.search(r"Unknown Command Group", text, re.I):
                raise CarrotError(
                    f"WS ошибка медиа: Unknown Command Group на {ws_url}. "
                    "Нужен порт 24712 (CARROT_WS_FILE_URL), не 24710."
                )
            if re.search(r'CmdGroup="HandShake"', text, re.I) and not re.search(
                r"MediaAssetLibrary|FolderStructure|<Asset[\s>]", text, re.I
            ):
                return
            if re.search(r'CmdGroup="MediaAssetLibrary"', text) or re.search(
                r"FolderStructure|<Asset[\s>/]|</Asset>|<Folder[\s>/]", text, re.I
            ):
                parse_folder_xml(text)
                request_next_folder()
                return
            if re.search(r'CmdName="[^"]*Error[^"]*"', text) or re.search(
                r'CmdGroup="Error"', text
            ):
                soft = bool(
                    re.search(r"not\s*found|не\s*найд|invalid|неверн", text, re.I)
                )
                if soft:
                    request_next_folder()
                    return
                m = re.search(r"<Message>([\s\S]*?)</Message>", text) or re.search(
                    r"<Description>([\s\S]*?)</Description>", text
                )
                raise CarrotError(
                    "WS ошибка медиа: "
                    + decode_carrot_text(m.group(1) if m else text[:220])
                )

    return sess.run(
        on_message,
        "Нужен порт 24712 (обмен файлами).",
    )


def run_playlist_session(
    ws_url: str,
    login: str,
    password: str,
    after_login_callback: Callable[
        [Callable[[str], None], Callable[[str], None]], None
    ],
    *,
    timeout_ms: int = 15000,
) -> Any:
    """
    Сессия 24710: ClientID → HandShake → LoginUnsecure → callback.

    after_login_callback(send, on_response_register) вызывается после LoginOk.
    on_response_register(handler) подписывает обработчик последующих WS-сообщений.
    Для завершения вызвать send._session.finish_ok / finish_err нельзя —
    используйте замыкание: callback получает send и должен вернуть результат
    через исключения/возврат не подходит; передайте finish через атрибуты.

    Практичнее вызывать delete_event_via_ws / create_events_via_ws напрямую.
    """
    if not ws_url:
        raise CarrotError("Не задан WebSocket URL")
    if not login or not password:
        raise ValueError("login/password обязательны")

    sess = _WsSession(ws_url, timeout_ms)
    started = False
    handlers: list[Callable[[str], None]] = []

    def register(handler: Callable[[str], None]) -> None:
        handlers.append(handler)

    def on_message(text: str) -> None:
        nonlocal started
        if sess.stage == "wait-client-id" and re.search(r'CmdGroup="ClientID"', text):
            sess.send_handshake_login(login, password)
            return
        if sess.stage == "login":
            if re.search(r'CmdName="LoginError"', text):
                m = re.search(r"<Message>([\s\S]*?)</Message>", text)
                raise CarrotError(
                    "WS LoginError: " + (m.group(1) if m else "неверный логин/пароль")
                )
            if re.search(r'CmdName="LoginOk"', text):
                sess.stage = "callback"
                if not started:
                    started = True
                    # Дать callback доступ к завершению сессии.
                    setattr(sess.send, "finish_ok", sess.finish_ok)
                    setattr(sess.send, "finish_err", sess.finish_err)
                    after_login_callback(sess.send, register)
                return
        if sess.stage == "callback":
            for h in list(handlers):
                h(text)

    return sess.run(on_message, "Порт 24710 должен быть доступен с этой машины.")

# ===== client =====

_FATAL_NET = re.compile(
    r"^(ECONNREFUSED|ENOTFOUND|EAI_AGAIN|ENETUNREACH|EHOSTUNREACH|"
    r"ERR_INVALID_URL|UNABLE_TO_VERIFY_LEAF_SIGNATURE|CERT_HAS_EXPIRED|"
    r"CERT_UNTRUSTED)$"
)


def _wrap_net_error(err: BaseException, url: str) -> CarrotError:
    code = getattr(err, "errno", None) or getattr(err, "strerror", "") or ""
    if isinstance(code, int):
        code = str(code)
    detail = str(err)
    if isinstance(err, requests.exceptions.ConnectionError):
        code = code or "ECONNREFUSED"
    elif isinstance(err, requests.exceptions.Timeout):
        code = code or "ETIMEDOUT"
    elif isinstance(err, requests.exceptions.SSLError):
        code = code or "CERT_UNTRUSTED"

    hint = ""
    refused = (
        code == "ECONNREFUSED"
        or "Connection refused" in detail
        or "10061" in detail  # WinError: target machine actively refused
        or "actively refused" in detail.lower()
    )
    if refused:
        port = ""
        try:
            from urllib.parse import urlparse

            port = str(urlparse(url).port or "")
        except Exception:
            port = ""
        if port in ("24710", "24712"):
            hint = (
                f" Порт {port} — это WebSocket Carrot, не REST. "
                "В Base URL нужен REST (часто :5001), не 24710/24712."
            )
        elif port in ("8088", "8080"):
            hint = (
                f" Порт {port} обычно не REST API Carrot "
                "(8088 — веб-плейлист). Укажи URL REST, часто :5001."
            )
        else:
            where = f" (порт {port})" if port else ""
            hint = (
                f" На этом адресе{where} никто не принимает TCP-соединения. "
                "Проверь, что Carrot Server запущен и REST слушает этот host:port "
                "(swagger /auth/generate). Не путай с WS 24710/24712 и с 8088."
            )
        code = code or "ECONNREFUSED"
    elif code in ("ENOTFOUND", "EAI_AGAIN") or "Name or service not known" in detail:
        hint = " Имя хоста не резолвится. Проверь CARROT_BASE_URL."
    elif "timed out" in detail.lower() or code == "ETIMEDOUT":
        hint = (
            " Таймаут. Сервер недоступен с этой машины (файрвол, VPN, неверный IP)."
        )
    elif re.search(r"CERT|UNABLE_TO_VERIFY|SSL", code + detail, re.I):
        hint = " HTTPS с самоподписанным сертификатом. Добавь в .env CARROT_INSECURE_TLS=1"
    if refused:
        msg = "Нет связи с Carrot" + (hint or ". Проверь адрес и что сервер запущен.")
    elif code in ("ENOTFOUND", "EAI_AGAIN") or "Name or service not known" in detail:
        msg = "Имя хоста не найдено. Проверь адрес Carrot."
    elif "timed out" in detail.lower() or code == "ETIMEDOUT":
        msg = "Carrot слишком долго не отвечает. Проверь сеть и адрес."
    elif re.search(r"CERT|UNABLE_TO_VERIFY|SSL", code + detail, re.I):
        msg = (
            "Проблема с HTTPS-сертификатом. "
            "Для самоподписанного сертификата добавь в .env CARROT_INSECURE_TLS=1."
        )
    else:
        msg = "Нет связи с Carrot. Проверь адрес и сеть."
        if hint:
            msg = msg.rstrip(".") + "." + hint
    return CarrotError(msg.strip(), url=url, code=str(code) if code else "")


def _looks_like_duplicate(text: str) -> bool:
    t = (text or "").lower()
    return bool(
        re.search(
            r"already\s*exists|уже\s*сущест|duplicate|повтор|одинаков|"
            r"external\s*id|externalid",
            t,
        )
    )


def _looks_like_in_use(text: str) -> bool:
    t = (text or "").lower()
    return bool(
        re.search(
            r"\bin\s*use\b|используется|inuse|ready|в\s*эфире|занят|"
            r"cannot\s*be\s*deleted|нельзя\s*удал",
            t,
        )
    )


def humanize_carrot_api_error(
    payload: Any = None,
    *,
    http_status: Optional[int] = None,
    fallback_text: str = "",
) -> tuple[str, Optional[int]]:
    """
    Понятный текст ошибки из ответа Carrot / ASP.NET.

    Возвращает (message, error_code?). Не включает HTTP-коды и дампы.
    """
    error_code: Optional[int] = None
    desc = ""
    data: Any = None
    if isinstance(payload, dict):
        data = payload.get("data") if isinstance(payload.get("data"), dict) else payload
        if isinstance(data, dict):
            raw_code = data.get("errorCode")
            if isinstance(raw_code, int) and raw_code != 0:
                error_code = raw_code
            desc = str(
                data.get("description")
                or data.get("message")
                or data.get("title")
                or ""
            ).strip()
        # ASP.NET validation / problem details
        errors = payload.get("errors") if isinstance(payload.get("errors"), dict) else None
        if errors:
            parts: list[str] = []
            fields: list[str] = []
            for field, msgs in errors.items():
                fields.append(str(field))
                if isinstance(msgs, list):
                    for m in msgs:
                        if m:
                            parts.append(str(m))
                elif msgs:
                    parts.append(str(msgs))
            if parts:
                joined = "; ".join(parts)
                field_blob = " ".join(fields)
                if _looks_like_duplicate(joined) or _looks_like_duplicate(field_blob):
                    return (
                        "Такой External id уже используется. Укажи уникальный идентификатор.",
                        42,
                    )
                return (joined, error_code)
        title = str(payload.get("title") or "").strip()
        if title and not desc:
            desc = title

    if error_code is not None:
        base = ERROR_MESSAGES.get(error_code) or "Ошибка Carrot"
        if error_code == 42 or _looks_like_duplicate(desc):
            if re.search(r"external", desc, re.I) or "external" in (fallback_text or "").lower():
                return (
                    "Такой External id уже используется. Укажи уникальный идентификатор.",
                    42,
                )
            return ("Такой объект уже есть в Carrot.", 42)
        if error_code == 41 or _looks_like_in_use(desc):
            return (
                "Ивент сейчас используется в Carrot и его нельзя удалить. "
                "Active (в эфире) удалять нельзя — сначала снимите с эфира. "
                "Ready можно выгрузить и удалить.",
                41,
            )
        if desc and desc.lower() not in base.lower():
            # Без сырых английских машинных фраз, если есть наш шаблон.
            if not re.search(r"errorcode|http\s*\d|stack|exception", desc, re.I):
                return (f"{base}: {desc}", error_code)
        return (base, error_code)

    blob = " ".join(x for x in (desc, fallback_text) if x)
    if _looks_like_duplicate(blob):
        return (
            "Такой External id уже используется. Укажи уникальный идентификатор.",
            42,
        )
    if _looks_like_in_use(blob):
        return (
            "Ивент сейчас используется в Carrot и его нельзя удалить. "
            "Active (в эфире) удалять нельзя — сначала снимите с эфира. "
            "Ready можно выгрузить и удалить.",
            41,
        )

    if http_status in (401, 403):
        return ("Нет доступа к Carrot. Проверь логин и пароль.", None)
    if http_status == 404:
        return ("Нужный объект или путь в Carrot не найден.", None)
    if http_status == 405:
        return ("Carrot не поддерживает это действие.", None)
    if http_status == 400:
        return (desc or "Carrot отклонил запрос: некорректные данные.", None)
    if http_status is not None and http_status >= 500:
        # 500 от Carrot часто = бизнес-ошибка, а не «сервер упал».
        if desc:
            return (desc, None)
        return ("Carrot не смог выполнить действие. Проверь данные и повтори.", None)
    if desc:
        return (desc, None)
    return ("Carrot отклонил запрос.", None)


def humanize_user_error(err: BaseException) -> str:
    """Короткий текст для UI из любого исключения."""
    if isinstance(err, CarrotError):
        text = (err.description or str(err) or "").strip()
    else:
        text = str(err or "").strip()
    if not text:
        return "Не удалось выполнить действие"
    # Срезаем старые технические хвосты, если где-то остались.
    text = re.sub(r"\bHTTP\s*\d{3}\b", "", text, flags=re.I)
    text = re.sub(r"\berrorCode\s*[=:]?\s*\d+\b", "", text, flags=re.I)
    text = re.sub(r"\s{2,}", " ", text).strip(" .:;—-")
    if _looks_like_duplicate(text):
        return "Такой External id уже используется. Укажи уникальный идентификатор."
    if _looks_like_in_use(text) or re.search(r"\bactive\b|в эфире", text, re.I):
        return (
            "Ивент сейчас используется в Carrot и его нельзя удалить. "
            "Active (в эфире) удалять нельзя — сначала снимите с эфира. "
            "Ready можно выгрузить и удалить."
        )
    if re.search(r"не удалось удалить", text, re.I) or re.search(
        r"REST:|WebSocket\s*\(|→\s*HTTP|<Command", text, re.I
    ):
        return (
            "Не удалось удалить ивент. "
            "Active удалять нельзя; для Ready сначала выгрузите его."
        )
    if len(text) > 280:
        text = text[:277].rstrip() + "…"
    return text or "Не удалось выполнить действие"


class CarrotClient:
    """Минимальный REST-клиент Carrot Broadcast с WS-fallback для create/delete/media."""

    def __init__(self, opts: Optional[dict[str, Any]] = None, **kwargs: Any) -> None:
        opts = dict(opts or {})
        opts.update(kwargs)
        if not opts.get("baseUrl") and not opts.get("base_url"):
            raise ValueError("baseUrl обязателен (напр. http://host:port/api)")

        base = opts.get("baseUrl") or opts.get("base_url")
        self.base_url = normalize_base_url(base)
        self.timeout_ms = (
            opts["timeoutMs"]
            if opts.get("timeoutMs") is not None
            else opts.get("timeout_ms", 10000)
        )
        self.login = opts.get("login")
        self.password = opts.get("password")
        self.notifications_enabled = bool(
            opts.get("notificationsEnabled", opts.get("notifications_enabled", False))
        )
        self.sender_id = opts.get("senderId") or opts.get("sender_id") or "ticker-client"
        self.receiver_id = (
            opts.get("receiverId") or opts.get("receiver_id") or "carrot-server"
        )
        self.ws_url = (
            opts.get("wsUrl")
            or opts.get("ws_url")
            or default_ws_url_from_base(self.base_url, 24710)
        )
        self.ws_file_url = (
            opts.get("wsFileUrl")
            or opts.get("ws_file_url")
            or default_ws_url_from_base(self.base_url, 24712)
        )

        self.token: Optional[str] = None
        self.token_acquired_at = 0.0
        self.token_ttl_ms = 55 * 60 * 1000
        self.max_retries = (
            opts["maxRetries"]
            if opts.get("maxRetries") is not None
            else opts.get("max_retries", 3)
        )

        self._message_id = 0
        self._all_events_cache: Optional[list[dict[str, Any]]] = None
        self._all_events_cache_at = 0.0
        self._all_events_cache_ttl_ms = (
            opts["allEventsCacheTtlMs"]
            if opts.get("allEventsCacheTtlMs") is not None
            else opts.get("all_events_cache_ttl_ms", 120000)
        )
        self._template_name_cache: dict[str, str] = {}
        self._media_assets_cache: Optional[list[dict[str, Any]]] = None
        self._media_assets_cache_at = 0.0
        self._media_assets_cache_ttl_s = float(
            opts.get("mediaAssetsCacheTtlS")
            if opts.get("mediaAssetsCacheTtlS") is not None
            else opts.get("media_assets_cache_ttl_s", 90)
        )
        self._media_cache_lock = threading.Lock()
        # Токен / MessageId / shared Session._request — под одним lock.
        # Сами TUS create/PATCH идут на отдельной Session и могут параллелиться.
        self._api_lock = threading.Lock()
        self._session = requests.Session()
        # DEV: колбэк трафика (channel=carrot). Сигнатура: fn(dict)
        self.traffic_hook = opts.get("traffic_hook") or opts.get("trafficHook")

    def _emit_traffic(self, **kwargs: Any) -> None:
        hook = getattr(self, "traffic_hook", None)
        if not callable(hook):
            return
        try:
            hook({**kwargs, "channel": kwargs.get("channel") or "carrot"})
        except Exception:
            pass

    # --- совместимость camelCase-свойств (как в JS) ---
    @property
    def baseUrl(self) -> str:  # noqa: N802
        return self.base_url

    @baseUrl.setter
    def baseUrl(self, v: str) -> None:  # noqa: N802
        self.base_url = v

    @property
    def wsUrl(self) -> Optional[str]:  # noqa: N802
        return self.ws_url

    @property
    def wsFileUrl(self) -> Optional[str]:  # noqa: N802
        return self.ws_file_url

    def invalidate_events_cache(self) -> None:
        """Сбросить кэш списка всех событий."""
        self._all_events_cache = None
        self._all_events_cache_at = 0.0

    # alias
    invalidateEventsCache = invalidate_events_cache

    def invalidate_media_cache(self) -> None:
        """Сбросить кэш deep-списка медиа."""
        with self._media_cache_lock:
            self._media_assets_cache = None
            self._media_assets_cache_at = 0.0

    invalidateMediaCache = invalidate_media_cache

    def _next_message_id(self) -> int:
        # Вызывать под self._api_lock.
        self._message_id += 1
        return self._message_id

    def _envelope_query(self) -> str:
        # Как Date.toISOString() в JS. Вызывать под self._api_lock.
        now = datetime.now(timezone.utc).isoformat(timespec="milliseconds").replace(
            "+00:00", "Z"
        )
        params = {
            "MessageId": str(self._next_message_id()),
            "Time": now,
            "SenderId": self.sender_id,
            "ReceiverId": self.receiver_id,
        }
        return "?" + urlencode(params)

    def _ensure_token(self) -> None:
        # Вызывать под self._api_lock.
        fresh = (
            self.token
            and (time.time() * 1000 - self.token_acquired_at) < self.token_ttl_ms
        )
        if not fresh:
            self._authenticate_under_lock()

    def _request(
        self,
        method: str,
        path: str,
        body: Any = None,
        *,
        auth: bool = True,
        _retried_auth: bool = False,
        timeout_ms: Optional[int] = None,
        max_retries: Optional[int] = None,
    ) -> Any:
        with self._api_lock:
            return self._request_locked(
                method,
                path,
                body,
                auth=auth,
                _retried_auth=_retried_auth,
                timeout_ms=timeout_ms,
                max_retries=max_retries,
            )

    def _request_locked(
        self,
        method: str,
        path: str,
        body: Any = None,
        *,
        auth: bool = True,
        _retried_auth: bool = False,
        timeout_ms: Optional[int] = None,
        max_retries: Optional[int] = None,
    ) -> Any:
        """Внутренний REST-вызов. Уже под self._api_lock."""
        if auth:
            self._ensure_token()

        url = self.base_url + path + self._envelope_query()
        headers = {"Content-Type": "application/json"}
        if auth and self.token:
            headers["Authorization"] = "Bearer " + self.token

        effective_timeout = (
            self.timeout_ms if timeout_ms is None else int(timeout_ms)
        )
        effective_retries = (
            self.max_retries if max_retries is None else int(max_retries)
        )
        timeout_s = max(effective_timeout, 1) / 1000.0
        last_err: Optional[CarrotError] = None

        for attempt in range(effective_retries + 1):
            t0 = time.time()
            try:
                kwargs: dict[str, Any] = {
                    "method": method,
                    "url": url,
                    "headers": headers,
                    "timeout": timeout_s,
                }
                if body is not None:
                    kwargs["json"] = body
                res = self._session.request(**kwargs)
                duration_ms = (time.time() - t0) * 1000.0

                if res.status_code == 401 and auth and not _retried_auth:
                    self._emit_traffic(
                        method=method,
                        url=url,
                        status=res.status_code,
                        duration_ms=duration_ms,
                        request_headers=headers,
                        request_body=body,
                        response_headers=dict(res.headers),
                        response_body=(res.text or "")[:2000],
                        note="401 → refresh token + retry",
                    )
                    self.token = None
                    self._ensure_token()
                    return self._request_locked(
                        method,
                        path,
                        body,
                        auth=auth,
                        _retried_auth=True,
                        timeout_ms=timeout_ms,
                        max_retries=max_retries,
                    )

                text = res.text or ""
                json_data: Any = None
                if text:
                    try:
                        json_data = res.json()
                    except ValueError:
                        ctype = res.headers.get("content-type") or "(нет)"
                        preview = re.sub(r"\s+", " ", text)[:220]
                        looks_html = bool(
                            re.search(r"<html|<!doctype html|<head|<body", text, re.I)
                        )
                        self._emit_traffic(
                            method=method,
                            url=url,
                            status=res.status_code,
                            duration_ms=duration_ms,
                            request_headers=headers,
                            request_body=body,
                            response_headers=dict(res.headers),
                            response_body=preview,
                            error="non-JSON response",
                        )
                        if looks_html:
                            msg = (
                                "Это не REST API Carrot, а веб-страница. "
                                "Укажи адрес REST (часто порт 5001), а не веб-плейлист (8088)."
                            )
                        else:
                            msg = "Carrot вернул неожиданный ответ. Проверь адрес REST API."
                        raise CarrotError(
                            msg,
                            http_status=res.status_code,
                            url=url,
                        )

                if not res.ok:
                    preview = re.sub(r"\s+", " ", text)[:220] if text else ""
                    msg, err_code = humanize_carrot_api_error(
                        json_data,
                        http_status=res.status_code,
                        fallback_text=preview,
                    )
                    self._emit_traffic(
                        method=method,
                        url=url,
                        status=res.status_code,
                        duration_ms=duration_ms,
                        request_headers=headers,
                        request_body=body,
                        response_headers=dict(res.headers),
                        response_body=json_data if json_data is not None else preview,
                        error=msg,
                    )
                    raise CarrotError(
                        msg,
                        http_status=res.status_code,
                        error_code=err_code,
                        description=msg,
                        url=url,
                    )

                data = json_data.get("data") if isinstance(json_data, dict) else None

                if (
                    isinstance(data, dict)
                    and isinstance(data.get("errorCode"), int)
                    and data["errorCode"] != 0
                ):
                    msg, err_code = humanize_carrot_api_error(
                        json_data, http_status=res.status_code
                    )
                    self._emit_traffic(
                        method=method,
                        url=url,
                        status=res.status_code,
                        duration_ms=duration_ms,
                        request_headers=headers,
                        request_body=body,
                        response_headers=dict(res.headers),
                        response_body=json_data,
                        error=msg,
                    )
                    raise CarrotError(
                        msg,
                        error_code=err_code if err_code is not None else data["errorCode"],
                        description=msg,
                    )

                self._emit_traffic(
                    method=method,
                    url=url,
                    status=res.status_code,
                    duration_ms=duration_ms,
                    request_headers=headers,
                    request_body=body,
                    response_headers=dict(res.headers),
                    response_body=json_data if json_data is not None else None,
                )
                return data
            except CarrotError:
                raise
            except Exception as err:
                duration_ms = (time.time() - t0) * 1000.0
                wrapped = _wrap_net_error(err, url)
                self._emit_traffic(
                    method=method,
                    url=url,
                    status=None,
                    duration_ms=duration_ms,
                    request_headers=headers,
                    request_body=body,
                    error=str(wrapped),
                )
                last_err = wrapped
                if _FATAL_NET.match(wrapped.code or "") or attempt >= effective_retries:
                    raise wrapped from err
                # Таймаут чтения: для неидемпотентных POST повтор опасен —
                # не ретраим ETIMEDOUT (сервер мог уже выполнить операцию).
                if (wrapped.code or "") == "ETIMEDOUT":
                    raise wrapped from err
                time.sleep(1.0 * (2**attempt))

        assert last_err is not None
        raise last_err

    def authenticate(self) -> str:
        """Получить JWT (POST /auth/generate); при 404 переключить суффикс /api."""
        with self._api_lock:
            return self._authenticate_under_lock()

    def _authenticate_under_lock(self) -> str:
        """JWT login. Уже под self._api_lock (из authenticate / _ensure_token)."""
        if not self.login or not self.password:
            raise ValueError("login/password обязательны")
        try:
            return self._authenticate_once_locked()
        except CarrotError as err:
            if err.http_status == 404 and re.search(r"/api$", self.base_url, re.I):
                self.base_url = re.sub(r"/api$", "", self.base_url, flags=re.I)
                return self._authenticate_once_locked()
            if err.http_status == 404 and not re.search(r"/api$", self.base_url, re.I):
                self.base_url = self.base_url + "/api"
                return self._authenticate_once_locked()
            raise

    def _authenticate_once_locked(self) -> str:
        data = self._request_locked(
            "POST",
            "/auth/generate",
            {
                "login": self.login,
                "password": self.password,
                "notificationsEnabled": self.notifications_enabled,
            },
            auth=False,
        )
        if not data or not data.get("token"):
            raise CarrotError("Сервер не вернул токен")
        self.token = data["token"]
        self.token_acquired_at = time.time() * 1000
        return self.token

    def refresh(self) -> Optional[str]:
        """Обновить JWT (PUT /auth/refresh)."""
        data = self._request("PUT", "/auth/refresh")
        if data and data.get("token"):
            self.token = data["token"]
            self.token_acquired_at = time.time() * 1000
        return self.token

    # ---------------- События ----------------

    def list_events(self) -> Any:
        """Список заголовков событий: [{id, name, changed, externalId}]."""
        return self._request("GET", "/events")

    listEvents = list_events

    def get_event(self, event_id: str) -> Any:
        """Полная структура события (с variables)."""
        return self._request("GET", "/events/" + quote(str(event_id), safe=""))

    getEvent = get_event

    def edit_variables(self, event_id: str, vars_list: list[dict[str, Any]]) -> Any:
        """Изменить переменные события: vars = [{name, value}, ...]."""
        return self._request(
            "PATCH",
            "/events/" + quote(str(event_id), safe="") + "/editVariables",
            vars_list,
        )

    editVariables = edit_variables

    def _try_once(
        self, method: str, path: str, body: Any = None
    ) -> dict[str, Any]:
        prev = self.max_retries
        self.max_retries = 0
        try:
            return {"ok": True, "data": self._request(method, path, body)}
        except Exception as err:
            return {
                "ok": False,
                "error": err,
                "httpStatus": err.http_status if isinstance(err, CarrotError) else None,
                "message": str(err),
            }
        finally:
            self.max_retries = prev

    def delete_event(self, event_id: str) -> Any:
        """
        Удалить событие.

        REST часто отдаёт 405 — перебор путей, затем WS RemoveEventFromDB (24710).
        """
        enc = quote(str(event_id), safe="")
        # Короткий список: REST часто 405, полный перебор сильно тормозит.
        rest_attempts = [
            {"method": "POST", "path": f"/events/{enc}/removeFromDB", "body": {}},
            {
                "method": "POST",
                "path": "/events/removeFromDB",
                "body": {"eventId": event_id},
            },
            {"method": "DELETE", "path": f"/events/{enc}", "body": None},
        ]

        last_err: Optional[BaseException] = None
        miss_count = 0
        for a in rest_attempts:
            r = self._try_once(a["method"], a["path"], a["body"])
            if r["ok"]:
                self.invalidate_events_cache()
                return r["data"]
            err = r.get("error")
            if isinstance(err, Exception):
                last_err = err
            if isinstance(err, CarrotError) and err.error_code in (41, 42, 44):
                raise err
            # Понятная бизнес-ошибка (не 404/405) — сразу пользователю.
            if (
                isinstance(err, CarrotError)
                and r.get("httpStatus")
                and r["httpStatus"] not in (404, 405)
                and (
                    err.error_code
                    or _looks_like_in_use(str(err))
                    or _looks_like_duplicate(str(err))
                )
            ):
                raise err
            if r.get("httpStatus") and r["httpStatus"] not in (404, 405):
                # Не технический дамп — короткий humanize.
                raise CarrotError(
                    humanize_user_error(err if isinstance(err, Exception) else CarrotError("Не удалось удалить ивент")),
                    http_status=r.get("httpStatus"),
                    error_code=err.error_code if isinstance(err, CarrotError) else None,
                    description=humanize_user_error(
                        err if isinstance(err, Exception) else CarrotError("Не удалось удалить ивент")
                    ),
                )
            if r.get("httpStatus") in (404, 405):
                miss_count += 1
                # Два «нет такого метода» подряд — сразу на WS, без лишних REST.
                if miss_count >= 2:
                    break

        try:
            ws_result = self.delete_event_via_websocket(event_id)
            self.invalidate_events_cache()
            return ws_result
        except Exception as ws_err:
            if isinstance(ws_err, CarrotError) and ws_err.error_code:
                raise ws_err
            msg = humanize_user_error(ws_err if isinstance(ws_err, Exception) else last_err or CarrotError(""))
            if _looks_like_in_use(msg) or _looks_like_in_use(str(ws_err)):
                msg = (
                    "Ивент сейчас используется в Carrot и его нельзя удалить. "
                    "Active удалять нельзя — сначала снимите с эфира. "
                    "Ready можно выгрузить и удалить."
                )
            elif not msg or "websocket" in msg.lower() or "http" in msg.lower():
                msg = (
                    "Не удалось удалить ивент. "
                    "Active удалять нельзя; для Ready сначала выгрузите его."
                )
            raise CarrotError(msg, description=msg, http_status=405) from ws_err

    deleteEvent = delete_event

    def delete_event_via_websocket(self, event_id: str) -> dict[str, Any]:
        """Удаление через WS API: Playlists / RemoveEventFromDB."""
        return delete_event_via_ws(
            self.ws_url or "",
            self.login or "",
            self.password or "",
            event_id,
            timeout_ms=max(self.timeout_ms, 15000),
        )

    deleteEventViaWebSocket = delete_event_via_websocket

    def find_event_id_by_name(self, name: str) -> Optional[str]:
        """Найти id события по точному имени (или None)."""
        lst = self.list_events() or []
        for h in lst:
            if h.get("name") == name:
                return h.get("id")
        return None

    findEventIdByName = find_event_id_by_name

    def get_template(self, template_id: str) -> Any:
        """Получить шаблон по id."""
        return self._request("GET", "/templates/" + quote(str(template_id), safe=""))

    getTemplate = get_template

    def list_templates(self) -> Any:
        """Список шаблонов."""
        return self._request("GET", "/templates")

    listTemplates = list_templates

    def normalize_template(self, raw: Any) -> Optional[dict[str, Any]]:
        """Нормализовать шаблон из REST (camelCase / PascalCase / обёртки)."""
        if not raw:
            return None
        t = (
            raw["template"]
            if isinstance(raw, dict)
            and raw.get("template")
            and not raw.get("id")
            and not raw.get("Id")
            else raw
        )
        if not isinstance(t, dict):
            return None
        tid = t.get("id") or t.get("Id") or ""
        name = t.get("name") or t.get("Name") or ""
        content_id = t.get("contentId") or t.get("ContentId") or ""
        if t.get("templateTypeInt") is not None:
            template_type_int = t["templateTypeInt"]
        elif t.get("TemplateTypeInt") is not None:
            template_type_int = t["TemplateTypeInt"]
        else:
            template_type_int = 1
        default_in_state = t.get("defaultInState") or t.get("DefaultInState") or ""
        closing_state = t.get("closingState") or t.get("ClosingState") or ""
        state_infos = t.get("stateInfos") or t.get("StateInfos") or []
        states: list[str] = []
        for s in state_infos if isinstance(state_infos, list) else []:
            st = (s.get("state") or s.get("State")) if isinstance(s, dict) else ""
            if st and st not in states:
                states.append(st)
        if default_in_state and default_in_state not in states:
            states.insert(0, default_in_state)
        if not states:
            states.append("IN")

        link_vars = (
            t.get("linkVars")
            or t.get("LinkVars")
            or t.get("variables")
            or t.get("Variables")
            or []
        )
        variables: list[dict[str, Any]] = []
        for v in link_vars if isinstance(link_vars, list) else []:
            if not v:
                continue
            if v.get("value") is not None:
                value = v["value"]
            elif v.get("Value") is not None:
                value = v["Value"]
            elif v.get("defaultValue") is not None:
                value = v["defaultValue"]
            elif v.get("DefaultValue") is not None:
                value = v["DefaultValue"]
            else:
                value = ""
            default_value = (
                v["defaultValue"]
                if v.get("defaultValue") is not None
                else (v["DefaultValue"] if v.get("DefaultValue") is not None else "")
            )
            nv = {
                "id": v.get("id") or v.get("Id") or "",
                "name": v.get("name") or v.get("Name") or "",
                "type": v.get("type") or v.get("Type") or "Text",
                "value": value,
                "fieldId": v.get("fieldId") or v.get("FieldId") or "",
                "defaultValue": default_value,
                "resetMedia": (
                    v["resetMedia"]
                    if v.get("resetMedia") is not None
                    else (v["ResetMedia"] if v.get("ResetMedia") is not None else True)
                ),
                "useTimecode": (
                    v["useTimecode"]
                    if v.get("useTimecode") is not None
                    else (
                        v["UseTimecode"] if v.get("UseTimecode") is not None else False
                    )
                ),
                "loop": (
                    v["loop"]
                    if v.get("loop") is not None
                    else (v["Loop"] if v.get("Loop") is not None else False)
                ),
                "locked": (
                    v["locked"]
                    if v.get("locked") is not None
                    else (v["Locked"] if v.get("Locked") is not None else False)
                ),
                "minValue": (
                    v["minValue"]
                    if v.get("minValue") is not None
                    else (v["MinValue"] if v.get("MinValue") is not None else "")
                ),
                "maxValue": (
                    v["maxValue"]
                    if v.get("maxValue") is not None
                    else (v["MaxValue"] if v.get("MaxValue") is not None else "")
                ),
                "useDataVars": (
                    v["useDataVars"]
                    if v.get("useDataVars") is not None
                    else (
                        v["UseDataVars"] if v.get("UseDataVars") is not None else False
                    )
                ),
            }
            if nv["name"]:
                variables.append(nv)

        return {
            "id": tid,
            "name": name,
            "contentId": content_id,
            "templateTypeInt": template_type_int,
            "defaultInState": default_in_state or states[0],
            "closingState": closing_state,
            "states": states,
            "variables": variables,
            "raw": t,
        }

    normalizeTemplate = normalize_template

    def get_normalized_template(self, template_id: str) -> dict[str, Any]:
        """Получить и нормализовать шаблон; кэширует имя."""
        raw = self.get_template(template_id)
        tpl = self.normalize_template(raw)
        if not tpl or not tpl.get("id"):
            raise CarrotError(f"Шаблон не найден или пустой ответ: {template_id}")
        if tpl.get("name"):
            self._template_name_cache[tpl["id"]] = tpl["name"]
        return tpl

    getNormalizedTemplate = get_normalized_template

    def list_normalized_templates(self) -> list[dict[str, Any]]:
        """Список нормализованных шаблонов (сортировка по имени)."""
        raw = self.list_templates()
        flat = self._flatten_templates(raw)
        out: list[dict[str, Any]] = []
        for t in flat:
            n = self.normalize_template(t)
            if n and n.get("id") and n.get("name"):
                self._template_name_cache[n["id"]] = n["name"]
            if n and n.get("id"):
                out.append(n)
        out.sort(key=lambda a: str(a.get("name") or "").casefold())
        return out

    listNormalizedTemplates = list_normalized_templates

    def create_events(
        self,
        entries: list[dict[str, Any]],
        *,
        auto_name: bool = True,
    ) -> dict[str, Any]:
        """
        Создать одно или несколько событий (REST POST /events/create; если путь
        недоступен — WS CreateEventInDB).

        entries: [{ name, templateId, contentId?, templateTypeInt?, state?, comment?, variables? }]
        Пустой ExternalId подменяется на Id. Проверок уникальности имени/ExternalId нет.
        Если auto_name и имя пустое — берётся значение первой переменной.
        """
        lst = list(entries) if isinstance(entries, list) else []
        if not lst:
            raise ValueError("Нужен непустой массив событий")

        prepared: list[dict[str, Any]] = []
        for i, e in enumerate(lst):
            e = e or {}
            if not e.get("templateId"):
                raise ValueError(f"Событие #{i + 1}: нужен templateId")

            content_id = e.get("contentId") or ""
            template_type_int = e.get("templateTypeInt")
            variables = list(e["variables"]) if isinstance(e.get("variables"), list) else []
            state = e.get("state") or "IN"
            name = str(e.get("name") or "").strip()

            if not content_id or template_type_int is None or not variables:
                tpl = self.get_normalized_template(e["templateId"])
                if not content_id:
                    content_id = tpl["contentId"]
                if template_type_int is None:
                    template_type_int = tpl["templateTypeInt"]
                if not e.get("state"):
                    state = tpl.get("defaultInState") or state
                if not variables:
                    variables = []
                    for v in tpl["variables"]:
                        nv = dict(v)
                        nv["value"] = (
                            v["value"]
                            if v.get("value") is not None and v["value"] != ""
                            else (v.get("defaultValue") or "")
                        )
                        variables.append(nv)
                else:
                    by_name = {v["name"]: v for v in tpl["variables"]}
                    merged = []
                    for v in variables:
                        meta = by_name.get(v.get("name"), {})
                        nv = {**meta, **v}
                        nv["value"] = (
                            (meta.get("defaultValue") or "")
                            if v.get("value") is None
                            else v["value"]
                        )
                        merged.append(nv)
                    variables = merged

            if not name and auto_name:
                name = name_from_first_variable(variables)
            if not name:
                raise ValueError(
                    f"Событие #{i + 1}: нужно имя"
                    + (
                        " или значение первой переменной"
                        if auto_name
                        else ""
                    )
                )

            if not content_id:
                raise ValueError(
                    f"Событие «{name}»: "
                    "у шаблона нет ContentId — создание невозможно"
                )

            eid = e.get("id") or str(uuid.uuid4())
            ext = e.get("externalId")
            if ext is not None and str(ext).strip() != "":
                external_id = str(ext).strip()
            else:
                external_id = eid

            prepared.append(
                {
                    "id": eid,
                    "name": name,
                    "externalId": external_id,
                    "templateId": e["templateId"],
                    "contentId": content_id,
                    "templateTypeInt": (
                        template_type_int if template_type_int is not None else 1
                    ),
                    "state": state or "IN",
                    "comment": e.get("comment") or "",
                    "variables": variables,
                }
            )

        seen_ext: dict[str, str] = {}
        for ev in prepared:
            ext = str(ev.get("externalId") or "").strip()
            if not ext:
                continue
            key = ext.lower()
            if key in seen_ext:
                raise ValueError(
                    f"Одинаковый External id «{ext}» у ивентов "
                    f"«{seen_ext[key]}» и «{ev.get('name') or '?'}». "
                    "У каждого ивента должен быть свой External id."
                )
            seen_ext[key] = str(ev.get("name") or "?")

        created: list[dict[str, Any]] = []
        need_ws: list[dict[str, Any]] = []
        var_errors: list[str] = []
        for ev in prepared:
            # Guide V.3: POST /events/create создаёт ивент с переменными шаблона,
            # значения задаются отдельно через PATCH /events/{id}/editVariables.
            values = [
                {
                    "name": v.get("name"),
                    "value": "" if v.get("value") is None else str(v["value"]),
                }
                for v in ev["variables"]
                if v.get("name")
            ]
            rest_body = {
                "eventName": ev["name"],
                "externalId": ev["externalId"],
                "templateId": ev["templateId"],
                "state": ev["state"],
                "comment": ev["comment"],
            }
            r = self._try_once("POST", "/events/create", rest_body)
            if r["ok"]:
                new_id = self._created_event_id(r.get("data"), ev["externalId"])
                if not new_id:
                    var_errors.append(
                        f"«{ev['name']}»: id созданного ивента не найден в ответе"
                    )
                    continue
                if values:
                    er = self._try_once(
                        "PATCH",
                        "/events/" + quote(str(new_id), safe="") + "/editVariables",
                        values,
                    )
                    if not er["ok"]:
                        var_errors.append(f"«{ev['name']}»: {er.get('message')}")
                created.append({"id": new_id, "name": ev["name"], "via": "rest"})
                continue
            err = r.get("error")
            if isinstance(err, CarrotError) and err.error_code:
                raise err
            if r.get("httpStatus") and r["httpStatus"] not in (404, 405):
                raise err or CarrotError("Не удалось создать ивент")
            need_ws.append(ev)

        if need_ws:
            self._emit_traffic(
                method="WS",
                url=self.ws_url or "",
                note="CreateEventInDB — REST /events/create не принял, создание через websocket",
                request_body={
                    "count": len(need_ws),
                    "names": [e.get("name") for e in need_ws],
                },
            )
            ws_created = self.create_events_via_websocket(need_ws)
            created.extend(ws_created)
        else:
            self._emit_traffic(
                method="POST",
                url=(self.base_url or "") + "/events/create",
                status=200,
                note="создание через REST POST /events/create; websocket не вызывался",
                request_body={
                    "via": "rest",
                    "ids": [c.get("id") for c in created],
                    "names": [c.get("name") for c in created],
                },
            )

        self.invalidate_events_cache()
        if var_errors:
            raise CarrotError(
                f"Создано ивентов: {len(created)}, но значения переменных "
                "не записаны: " + "; ".join(var_errors)
            )
        return {"created": created}

    createEvents = create_events

    def _created_event_id(self, data: Any, external_id: str) -> str:
        if isinstance(data, str) and data.strip():
            return data.strip()
        if isinstance(data, dict):
            for k in ("id", "Id", "eventId", "EventId"):
                if data.get(k):
                    return str(data[k])
            inner = data.get("event") or data.get("Event")
            if isinstance(inner, dict) and (inner.get("id") or inner.get("Id")):
                return str(inner.get("id") or inner.get("Id"))
        self.invalidate_events_cache()
        events = self.list_events()
        if isinstance(events, dict):
            events = events.get("data") or events.get("events") or []
        for e in events if isinstance(events, list) else []:
            if isinstance(e, dict) and str(
                e.get("externalId") or e.get("ExternalId") or ""
            ) == str(external_id):
                return str(e.get("id") or e.get("Id") or "")
        return ""

    def create_events_via_websocket(
        self, events: list[dict[str, Any]]
    ) -> list[dict[str, Any]]:
        """Создание через WS API: Playlists / CreateEventInDB."""
        return create_events_via_ws(
            self.ws_url or "",
            self.login or "",
            self.password or "",
            events,
            timeout_ms=max(self.timeout_ms * max(len(events), 1), 20000),
        )

    createEventsViaWebSocket = create_events_via_websocket

    # ---------------- Медиа ----------------

    def list_media_assets(self, opts: Optional[dict[str, Any]] = None) -> list[dict[str, Any]]:
        """Список медиа: REST GET /assets/folder/{id} (BFS), затем WS 24712."""
        opts = opts or {}
        deep = opts.get("deep", True) is not False
        preferred_root = opts.get("folderId") or MEDIA_ROOT_FOLDER_ID
        no_cache = bool(opts.get("noCache") or opts.get("no_cache"))
        use_cache = (
            deep
            and not no_cache
            and preferred_root == MEDIA_ROOT_FOLDER_ID
            and self._media_assets_cache_ttl_s > 0
        )
        if use_cache:
            with self._media_cache_lock:
                age = time.time() - self._media_assets_cache_at
                if (
                    self._media_assets_cache is not None
                    and age < self._media_assets_cache_ttl_s
                ):
                    return list(self._media_assets_cache)

        via_rest = self.list_media_assets_via_rest_folder(
            {"folderId": preferred_root, "deep": deep}
        )
        assets: Optional[list[dict[str, Any]]] = None
        if via_rest["assets"]:
            print(
                f"[media] REST /assets/folder: {len(via_rest['assets'])} "
                f"активов, папок={via_rest['foldersOk']}"
            )
            assets = via_rest["assets"]
        else:
            rest_paths = ["/media", "/assets", "/mediaAssets", "/media/assets"]
            for path in rest_paths:
                r = self._try_once("GET", path)
                if r["ok"]:
                    flat = self._flatten_media(r["data"])
                    if flat:
                        print(f"[media] REST {path}: {len(flat)}")
                        assets = flat
                        break

        if assets is None:
            try:
                via_ws = self.list_media_assets_via_websocket(
                    {"folderId": preferred_root, "deep": deep}
                )
                if via_ws:
                    print(f"[media] WS 24712: {len(via_ws)} активов")
                    assets = via_ws
            except Exception as err:
                hint = via_rest.get("lastErr") or str(err) or "пустой ответ"
                raise CarrotError(
                    "Медиа не загрузились. REST /assets/folder пуст"
                    + ("" if via_rest.get("foldersOk") else " (папки не открылись)")
                    + f"; WS: {hint}",
                    code=getattr(err, "code", None),
                    url=getattr(err, "url", None),
                ) from err

        if assets is None:
            raise CarrotError(
                "Медиа не найдены: REST /assets/folder/{id} вернул 0 активов"
                + (
                    f" (папок просмотрено: {via_rest['foldersOk']})"
                    if via_rest.get("foldersOk")
                    else " (не удалось открыть ни одну папку"
                    + (f": {via_rest['lastErr']}" if via_rest.get("lastErr") else "")
                    + ")"
                )
                + ". Проверь GUID корня и доступ к REST/WS 24712."
            )

        if use_cache:
            with self._media_cache_lock:
                self._media_assets_cache = list(assets)
                self._media_assets_cache_at = time.time()
        return assets

    listMediaAssets = list_media_assets

    def upload_asset(
        self,
        file_bytes: Union[bytes, bytearray],
        filename: str,
        folder_id: Optional[str] = None,
        *,
        chunk_size: int = 1024 * 1024,
    ) -> dict[str, Any]:
        """
        Загрузить файл в медиабиблиотеку Carrot (REST API Guide V.3, §6 «Ассеты»).

        Протокол TUS 1.0.0, три шага:
          1) POST /assets/upload — создать сессию (Upload-Length, Upload-Metadata)
          2) PATCH /assets/upload/{fileId} — чанки сырых байт
          3) POST /assets/register/{fileId} — зарегистрировать как Asset в папке

        Возвращает нормализованный ассет {id, name, assetTypeInt/type, …}.
        Значение медиа-переменной события: ``{id};{name}``.

        Потокобезопасно: TUS create/PATCH на отдельной Session, общий lock
        только на токен / MessageId / register.
        """
        data = bytes(file_bytes or b"")
        name = (filename or "").strip()
        if not name:
            raise ValueError("Нужно имя файла (filename)")
        if not data:
            raise ValueError("Пустой файл")

        timeout_s = max(self.timeout_ms / 1000.0, 60.0)
        meta = "filename " + base64.b64encode(name.encode("utf-8")).decode("ascii")

        with requests.Session() as http:
            with self._api_lock:
                self._ensure_token()
                token = self.token or ""
                create_url = self.base_url + "/assets/upload" + self._envelope_query()

            create_headers = {
                "Authorization": "Bearer " + token,
                "Tus-Resumable": "1.0.0",
                "Upload-Length": str(len(data)),
                "Upload-Metadata": meta,
            }
            try:
                res = http.post(
                    create_url, headers=create_headers, data=b"", timeout=timeout_s
                )
            except Exception as err:
                raise _wrap_net_error(err, create_url) from err

            if res.status_code == 401:
                with self._api_lock:
                    self.token = None
                    self._ensure_token()
                    token = self.token or ""
                    create_url = (
                        self.base_url + "/assets/upload" + self._envelope_query()
                    )
                create_headers["Authorization"] = "Bearer " + token
                try:
                    res = http.post(
                        create_url, headers=create_headers, data=b"", timeout=timeout_s
                    )
                except Exception as err:
                    raise _wrap_net_error(err, create_url) from err

            if res.status_code not in (200, 201):
                raise CarrotError(
                    "Не удалось начать загрузку медиафайла в Carrot",
                    http_status=res.status_code,
                    url=create_url,
                )

            location = res.headers.get("Location") or res.headers.get("location") or ""
            file_id = location.rstrip("/").split("/")[-1] if location else ""
            if not file_id:
                try:
                    body = res.json()
                    file_id = (
                        (body.get("data") or {}).get("fileId")
                        or body.get("fileId")
                        or ""
                    )
                except Exception:
                    file_id = ""
            if not file_id:
                raise CarrotError(
                    "Carrot не вернул идентификатор загружаемого файла",
                    http_status=res.status_code,
                    url=create_url,
                )
            if "?" in str(file_id):
                file_id = str(file_id).split("?", 1)[0]

            offset = 0
            while offset < len(data):
                chunk = data[offset : offset + chunk_size]
                with self._api_lock:
                    token = self.token or ""
                    patch_url = (
                        self.base_url
                        + "/assets/upload/"
                        + quote(str(file_id), safe="")
                        + self._envelope_query()
                    )
                patch_headers = {
                    "Authorization": "Bearer " + token,
                    "Tus-Resumable": "1.0.0",
                    "Upload-Offset": str(offset),
                    "Content-Type": "application/offset+octet-stream",
                    "Content-Length": str(len(chunk)),
                }
                try:
                    pres = http.patch(
                        patch_url, headers=patch_headers, data=chunk, timeout=timeout_s
                    )
                except Exception as err:
                    raise _wrap_net_error(err, patch_url) from err

                if pres.status_code == 401:
                    with self._api_lock:
                        self.token = None
                        self._ensure_token()
                        token = self.token or ""
                        patch_url = (
                            self.base_url
                            + "/assets/upload/"
                            + quote(str(file_id), safe="")
                            + self._envelope_query()
                        )
                    patch_headers["Authorization"] = "Bearer " + token
                    try:
                        pres = http.patch(
                            patch_url,
                            headers=patch_headers,
                            data=chunk,
                            timeout=timeout_s,
                        )
                    except Exception as err:
                        raise _wrap_net_error(err, patch_url) from err

                if pres.status_code not in (200, 204):
                    raise CarrotError(
                        "Не удалось передать медиафайл в Carrot",
                        http_status=pres.status_code,
                        url=patch_url,
                    )

                off_hdr = pres.headers.get("Upload-Offset") or pres.headers.get(
                    "upload-offset"
                )
                if off_hdr is not None and str(off_hdr).strip() != "":
                    try:
                        offset = int(off_hdr)
                        continue
                    except ValueError:
                        pass
                offset += len(chunk)

            folder = (folder_id or "").strip() or MEDIA_ROOT_FOLDER_ID
            # Register на больших файлах: длинный таймаут, без ретраев.
            size_mb = max(0, len(data) - 10 * 1024 * 1024) / (1024 * 1024)
            register_timeout_ms = int(max(120_000, 120_000 + size_mb * 1000))
            try:
                asset_raw = self._request(
                    "POST",
                    "/assets/register/" + quote(str(file_id), safe=""),
                    folder,
                    timeout_ms=register_timeout_ms,
                    max_retries=0,
                )
                asset = self._normalize_asset(asset_raw, fallback_name=name)
            except CarrotError as err:
                if self._register_may_have_succeeded(err):
                    found = self._find_asset_by_name(name, folder)
                    if found:
                        asset = self._normalize_asset(found, fallback_name=name)
                    else:
                        raise
                else:
                    raise
            self.invalidate_media_cache()
            return asset

    uploadAsset = upload_asset

    def _register_may_have_succeeded(self, err: CarrotError) -> bool:
        """Таймаут или «нет во temporary» — возможен уже успешный register на сервере."""
        if (err.code or "") == "ETIMEDOUT":
            return True
        msg = (str(err) or "").lower()
        if err.error_code == 2 and (
            "temporary storage" in msg or "file not found" in msg
        ):
            return True
        if "temporary storage" in msg:
            return True
        return False

    def _find_asset_by_name(
        self, filename: str, folder_id: str
    ) -> Optional[dict[str, Any]]:
        """Искать ассет по имени в папке (после неоднозначного register)."""
        want = (filename or "").strip().lower()
        if not want:
            return None
        try:
            via = self.list_media_assets_via_rest_folder(
                {"folderId": folder_id or MEDIA_ROOT_FOLDER_ID, "deep": False}
            )
        except Exception:
            return None
        for raw in via.get("assets") or []:
            if not isinstance(raw, dict):
                continue
            n = (
                raw.get("name")
                or raw.get("Name")
                or ""
            )
            if str(n).strip().lower() == want:
                return raw
        return None

    def _normalize_asset(
        self, raw: Any, fallback_name: str = ""
    ) -> dict[str, Any]:
        """Привести Asset из REST к {id, name, assetTypeInt, parentId}."""
        if not raw or not isinstance(raw, dict):
            raise CarrotError("Пустой ответ register ассета")
        aid = raw.get("id") or raw.get("ID") or raw.get("assetId") or raw.get("AssetId")
        name = raw.get("name") or raw.get("Name") or fallback_name or ""
        if not aid:
            raise CarrotError("Ответ register без id ассета")
        typ = raw.get("type")
        if typ is None:
            typ = raw.get("assetTypeInt")
            if typ is None:
                typ = raw.get("AssetTypeInt")
        return {
            "id": aid,
            "name": name,
            "assetTypeInt": typ,
            "type": typ,
            "parentId": raw.get("parentId")
            or raw.get("ParentID")
            or raw.get("ParentId")
            or "",
            "changed": raw.get("changed") or raw.get("Changed"),
        }

    def list_media_assets_via_rest_folder(
        self, opts: Optional[dict[str, Any]] = None
    ) -> dict[str, Any]:
        """Swagger: GET /assets/folder/{folderId} — обход дерева папок."""
        opts = opts or {}
        deep = opts.get("deep", True) is not False
        preferred_root = opts.get("folderId") or MEDIA_ROOT_FOLDER_ID
        pending: list[str] = []
        for fid in (preferred_root, MEDIA_EMPTY_FOLDER_ID, MEDIA_ROOT_FOLDER_ID):
            if fid and fid not in pending:
                pending.append(fid)
        fetched: dict[str, bool] = {}
        assets: list[dict[str, Any]] = []
        seen: dict[str, bool] = {}
        folders_ok = 0
        last_err: Optional[str] = None
        scanned = 0

        while pending and scanned < MEDIA_MAX_FOLDERS:
            fid = pending.pop(0)
            if not fid or fetched.get(fid):
                continue
            fetched[fid] = True
            scanned += 1
            r = self._try_once("GET", "/assets/folder/" + quote(str(fid), safe=""))
            if not r["ok"]:
                last_err = r.get("message") or "Не удалось прочитать папку медиа"
                continue
            folders_ok += 1
            parsed = self._parse_media_folder_payload(r["data"])
            for a in parsed["assets"]:
                if not a.get("id") or seen.get(a["id"]):
                    continue
                seen[a["id"]] = True
                assets.append(a)
            if deep:
                for child in parsed["folderIds"]:
                    if (
                        child
                        and not fetched.get(child)
                        and child not in pending
                        and len(pending) + scanned < MEDIA_MAX_FOLDERS
                    ):
                        pending.append(child)

        assets.sort(key=lambda a: str(a.get("name") or "").casefold())
        return {
            "assets": assets,
            "foldersOk": folders_ok,
            "lastErr": last_err,
            "scanned": scanned,
        }

    listMediaAssetsViaRestFolder = list_media_assets_via_rest_folder

    def _parse_media_folder_payload(self, raw: Any) -> dict[str, Any]:
        assets: list[dict[str, Any]] = []
        folder_ids: list[str] = []
        seen_a: dict[str, bool] = {}
        seen_f: dict[str, bool] = {}

        def add_folder(fid: Any) -> None:
            if not fid or seen_f.get(fid):
                return
            seen_f[fid] = True
            folder_ids.append(fid)

        def add_asset(node: dict[str, Any]) -> None:
            aid = node.get("id") or node.get("ID") or node.get("assetId") or node.get("AssetId")
            if not aid or seen_a.get(aid):
                return
            name = node.get("name") or node.get("Name")
            seen_a[aid] = True
            assets.append(
                {
                    "id": aid,
                    "name": name if name is not None and str(name) != "" else aid,
                    "assetTypeInt": (
                        node["assetTypeInt"]
                        if node.get("assetTypeInt") is not None
                        else node.get("AssetTypeInt")
                    ),
                    "parentId": (
                        node.get("parentId")
                        or node.get("ParentID")
                        or node.get("ParentId")
                        or ""
                    ),
                }
            )

        def walk(node: Any, under: str) -> None:
            if not node:
                return
            if isinstance(node, list):
                for n in node:
                    walk(n, under)
                return
            if not isinstance(node, dict):
                return

            aid = node.get("id") or node.get("ID") or node.get("assetId") or node.get("AssetId")
            name = node.get("name") or node.get("Name")
            has_type = (
                node.get("assetTypeInt") is not None
                or node.get("AssetTypeInt") is not None
            )
            type_str = str(node.get("type") or node.get("kind") or "").lower()
            is_asset = bool(
                aid and (has_type or type_str == "asset" or under == "assets")
            )
            is_folder = bool(
                aid
                and not is_asset
                and (
                    type_str == "folder"
                    or under == "folders"
                    or (
                        name is not None
                        and (
                            node.get("parentId") is not None
                            or node.get("ParentID") is not None
                            or node.get("ParentId") is not None
                        )
                        and not has_type
                    )
                )
            )
            if is_asset:
                add_asset(node)
            elif is_folder:
                add_folder(aid)

            walk(node.get("assets") or node.get("Assets"), "assets")
            walk(node.get("items") or node.get("Items"), under)
            walk(node.get("folders") or node.get("Folders"), "folders")
            walk(node.get("folderStructure") or node.get("FolderStructure"), under)
            walk(node.get("children"), under)

        walk(raw, "")
        return {"assets": assets, "folderIds": folder_ids}

    def _flatten_media(self, raw: Any) -> list[dict[str, Any]]:
        assets = self._parse_media_folder_payload(raw)["assets"]
        assets.sort(key=lambda a: str(a.get("name") or "").casefold())
        return assets

    def list_media_assets_via_websocket(
        self, opts: Optional[dict[str, Any]] = None
    ) -> list[dict[str, Any]]:
        """Медиа по WS обмена файлами (порт 24712), HandShake без LoginUnsecure."""
        opts = opts or {}
        preferred_root = opts.get("folderId") or MEDIA_ROOT_FOLDER_ID
        deep = opts.get("deep", True) is not False
        ws_url = opts.get("wsUrl") or self.ws_file_url or self.ws_url
        return list_media_via_ws(
            ws_url or "",
            self.login or "",
            self.password or "",
            folder_id=preferred_root,
            deep=deep,
            timeout_ms=max(self.timeout_ms, 45000),
        )

    listMediaAssetsViaWebSocket = list_media_assets_via_websocket

    def _flatten_templates(self, raw: Any) -> list[Any]:
        if not raw:
            return []
        if isinstance(raw, list):
            out: list[Any] = []
            for t in raw:
                if not t:
                    continue
                if isinstance(t, dict) and t.get("id") and (
                    t.get("name") is not None or t.get("templateTypeInt") is not None
                ):
                    out.append(t)
                    continue
                if isinstance(t, dict) and isinstance(t.get("templates"), list):
                    out.extend(self._flatten_templates(t["templates"]))
                if isinstance(t, dict) and (
                    isinstance(t.get("templateGroups"), list)
                    or isinstance(t.get("groups"), list)
                ):
                    out.extend(
                        self._flatten_templates(t.get("templateGroups") or t.get("groups"))
                    )
            return out
        if isinstance(raw, dict) and (
            isinstance(raw.get("templates"), list) or isinstance(raw.get("items"), list)
        ):
            return self._flatten_templates(raw.get("templates") or raw.get("items"))
        return []

    def _unwrap_event(self, raw: Any) -> Any:
        if not raw:
            return raw
        if isinstance(raw, dict) and raw.get("event") and not raw.get("id"):
            event = dict(raw["event"])
            tpl = raw.get("template")
            if tpl and tpl.get("name") and not event.get("templateName"):
                event["templateName"] = tpl["name"]
            if tpl and tpl.get("id") and not event.get("templateId"):
                event["templateId"] = tpl["id"]
            return event
        if (
            isinstance(raw, dict)
            and raw.get("template")
            and raw["template"].get("name")
            and not raw.get("templateName")
        ):
            raw["templateName"] = raw["template"]["name"]
        return raw

    def _resolve_template_names(
        self,
        template_ids: list[str],
        seed_templates: Optional[list[Any]] = None,
    ) -> dict[str, str]:
        name_map: dict[str, str] = dict(self._template_name_cache)
        for t in seed_templates or []:
            if t and t.get("id"):
                name_map[t["id"]] = t.get("name") or ""
        missing: list[str] = []
        seen: dict[str, bool] = {}
        for tid in template_ids:
            if not tid or seen.get(tid):
                continue
            seen[tid] = True
            if tid in name_map:
                continue
            missing.append(tid)

        def fetch_one(tid: str) -> tuple[str, str]:
            try:
                t = self.get_template(tid)
                return tid, (t.get("name") if t and t.get("name") else "")
            except Exception:
                return tid, ""

        concurrency = 12
        for i in range(0, len(missing), concurrency):
            chunk = missing[i : i + concurrency]
            with ThreadPoolExecutor(max_workers=concurrency) as pool:
                futs = [pool.submit(fetch_one, tid) for tid in chunk]
                for fut in as_completed(futs):
                    tid, name = fut.result()
                    name_map[tid] = name

        for k, v in name_map.items():
            self._template_name_cache[k] = v
        return name_map

    def list_playlist_events(self, playlist_id: str) -> list[dict[str, Any]]:
        """
        События, на которые ссылаются элементы сценария внутри плейлиста.

        Возвращает [{ event, item, story }] (уникальность по event.id).
        """
        pl = self.get_playlist(playlist_id)
        stories = []
        if pl:
            stories = pl.get("stories") or pl.get("scenarios") or []
        seed_templates = (pl.get("templates") if pl else None) or []
        seen: dict[str, bool] = {}
        out: list[dict[str, Any]] = []
        template_ids: list[str] = []

        for st in stories:
            items = st.get("items")
            if not items:
                full = self.get_story(st["id"])
                items = full.get("items") if full else []
            for item in items or []:
                event_id = item.get("eventId") if item else None
                if not event_id or seen.get(event_id):
                    continue
                seen[event_id] = True
                try:
                    event = self._unwrap_event(self.get_event(event_id))
                except Exception as err:
                    event = {
                        "id": event_id,
                        "name": item.get("eventName") or event_id,
                        "_fetchError": str(err),
                    }
                if event and event.get("templateId"):
                    template_ids.append(event["templateId"])
                out.append(
                    {
                        "event": event,
                        "item": item,
                        "story": {"id": st.get("id"), "name": st.get("name")},
                    }
                )

        top_events = (pl.get("events") if pl else None) or []
        for ev in top_events:
            if not ev or not ev.get("id") or seen.get(ev["id"]):
                continue
            seen[ev["id"]] = True
            if ev.get("templateId"):
                template_ids.append(ev["templateId"])
            out.append(
                {
                    "event": ev,
                    "item": {},
                    "story": {"id": "", "name": ""},
                }
            )

        name_by_id = self._resolve_template_names(template_ids, seed_templates)
        for row in out:
            ev = row.get("event")
            if not ev:
                continue
            if (
                not ev.get("templateName")
                and ev.get("templateId")
                and name_by_id.get(ev["templateId"])
            ):
                ev["templateName"] = name_by_id[ev["templateId"]]
        return out

    listPlaylistEvents = list_playlist_events

    def list_all_events(self, opts: Optional[dict[str, Any]] = None) -> list[dict[str, Any]]:
        """
        Все события из БД (GET /events), без привязки к плейлисту.

        Кэш 120 с (настраивается). Формат строк как у list_playlist_events.
        """
        opts = opts or {}
        force = bool(opts.get("force"))
        now = time.time() * 1000
        if (
            not force
            and self._all_events_cache is not None
            and (now - self._all_events_cache_at) < self._all_events_cache_ttl_ms
        ):
            return self._all_events_cache

        headers = self.list_events() or []

        try:
            seed_templates = self._flatten_templates(self.list_templates())
        except Exception:
            seed_templates = []

        out: list[dict[str, Any]] = []
        template_ids: list[str] = []
        need_detail: list[dict[str, Any]] = []

        for h in headers:
            h = h or {}
            event = {
                "id": h.get("id"),
                "name": h.get("name") or h.get("id"),
                "created": (
                    h["created"] if h.get("created") is not None else h.get("Created")
                ),
                "changed": (
                    h["changed"] if h.get("changed") is not None else h.get("Changed")
                ),
                "externalId": (
                    h["externalId"]
                    if h.get("externalId") is not None
                    else h.get("ExternalId")
                ),
                "templateId": h.get("templateId")
                or ((h.get("template") or {}).get("id") if h.get("template") else "")
                or "",
                "templateName": h.get("templateName")
                or ((h.get("template") or {}).get("name") if h.get("template") else "")
                or "",
            }
            if event["templateId"]:
                template_ids.append(event["templateId"])
            elif not event["templateName"]:
                need_detail.append(event)
            out.append({"event": event, "item": {}, "story": {"id": "", "name": ""}})

        if need_detail:

            def fetch_detail(event: dict[str, Any]) -> None:
                try:
                    full = self._unwrap_event(self.get_event(event["id"]))
                    if not full:
                        return
                    if full.get("name"):
                        event["name"] = full["name"]
                    if full.get("created") is not None:
                        event["created"] = full["created"]
                    if full.get("changed") is not None:
                        event["changed"] = full["changed"]
                    if full.get("externalId"):
                        event["externalId"] = full["externalId"]
                    if full.get("templateId"):
                        event["templateId"] = full["templateId"]
                    if full.get("templateName"):
                        event["templateName"] = full["templateName"]
                    if event.get("templateId"):
                        template_ids.append(event["templateId"])
                except Exception as err:
                    event["_fetchError"] = str(err)

            concurrency = 16
            for i in range(0, len(need_detail), concurrency):
                chunk = need_detail[i : i + concurrency]
                with ThreadPoolExecutor(max_workers=concurrency) as pool:
                    list(pool.map(fetch_detail, chunk))

        name_by_id = self._resolve_template_names(template_ids, seed_templates)
        for row in out:
            ev = row.get("event")
            if not ev:
                continue
            if (
                not ev.get("templateName")
                and ev.get("templateId")
                and name_by_id.get(ev["templateId"])
            ):
                ev["templateName"] = name_by_id[ev["templateId"]]

        self._all_events_cache = out
        self._all_events_cache_at = time.time() * 1000
        return out

    listAllEvents = list_all_events

    # ---------------- Плейлисты / истории ----------------

    def list_playlists(self) -> Any:
        """Список плейлистов."""
        return self._request("GET", "/playlists")

    listPlaylists = list_playlists

    def get_playlist(self, playlist_id: str) -> Any:
        """Получить плейлист по id."""
        return self._request("GET", "/playlists/" + quote(str(playlist_id), safe=""))

    getPlaylist = get_playlist

    def get_story(self, story_id: str) -> Any:
        """Получить историю/сценарий по id."""
        return self._request("GET", "/stories/" + quote(str(story_id), safe=""))

    getStory = get_story

    def get_item(self, item_id: str) -> Any:
        """Получить элемент сценария по id."""
        return self._request("GET", "/items/" + quote(str(item_id), safe=""))

    getItem = get_item

    def load_item(self, item_id: str) -> Any:
        """Прогрузить элемент (Unloaded → Loading → Ready)."""
        return self._request(
            "POST", "/items/" + quote(str(item_id), safe="") + "/load"
        )

    loadItem = load_item

    def take_in_item(self, item_id: str, body: Optional[dict[str, Any]] = None) -> Any:
        """Выдать в эфир. body: { timeStamp?, duration? }."""
        return self._request(
            "POST",
            "/items/" + quote(str(item_id), safe="") + "/takeIn",
            body or {},
        )

    takeInItem = take_in_item

    def take_out_item(self, item_id: str, body: Optional[dict[str, Any]] = None) -> Any:
        """Снять с эфира (Closing State). body: { timeStamp?}."""
        return self._request(
            "POST",
            "/items/" + quote(str(item_id), safe="") + "/takeOut",
            body or {},
        )

    takeOutItem = take_out_item

    def unload_item(self, item_id: str) -> Any:
        """Выгрузить элемент (освобождает память)."""
        return self._request(
            "POST", "/items/" + quote(str(item_id), safe="") + "/unload"
        )

    unloadItem = unload_item

    # Unloaded=0, Loading=1, Ready=2, Active=3
    ITEM_STATUS_LABELS = {
        0: "Unloaded",
        1: "Загрузка",
        2: "Ready",
        3: "В эфире",
    }

    @staticmethod
    def _item_status_int(item: Optional[dict[str, Any]]) -> int:
        if not isinstance(item, dict):
            return 0
        raw = item.get("statusInt")
        if raw is None:
            raw = item.get("StatusInt")
        if raw is None:
            raw = item.get("status")
        if raw is None:
            raw = item.get("Status")
        try:
            return int(raw)
        except (TypeError, ValueError):
            return 0

    def find_event_engine_usages(
        self, event_ids: list[str]
    ) -> list[dict[str, Any]]:
        """
        Элементы плейлистов, где выбранные ивенты сейчас загружены в движок.

        Статусы Loading(1) / Ready(2) / Active(3). Unloaded(0) пропускаем.
        Плейлисты читаются параллельно (небольшой пул), без смены логики поиска.
        """
        wanted = {str(i).strip() for i in (event_ids or []) if str(i).strip()}
        if not wanted:
            return []

        try:
            playlists = self.list_playlists() or []
        except Exception:
            playlists = []
        if isinstance(playlists, dict):
            playlists = (
                playlists.get("data")
                or playlists.get("playlists")
                or playlists.get("items")
                or []
            )

        pl_headers: list[tuple[str, str]] = []
        for plh in playlists if isinstance(playlists, list) else []:
            if not isinstance(plh, dict):
                continue
            pl_id = str(plh.get("id") or plh.get("Id") or "").strip()
            if not pl_id:
                continue
            pl_name = str(plh.get("name") or plh.get("Name") or "").strip()
            pl_headers.append((pl_id, pl_name))

        def _scan_playlist(header: tuple[str, str]) -> list[dict[str, Any]]:
            pl_id, pl_name = header
            found: list[dict[str, Any]] = []
            try:
                pl = self.get_playlist(pl_id) or {}
            except Exception:
                return found
            if isinstance(pl, dict) and (pl.get("name") or pl.get("Name")):
                pl_name = str(pl.get("name") or pl.get("Name") or pl_name)
            stories = []
            if isinstance(pl, dict):
                stories = pl.get("stories") or pl.get("scenarios") or []
            for st in stories if isinstance(stories, list) else []:
                if not isinstance(st, dict):
                    continue
                items = st.get("items")
                if not items:
                    sid = st.get("id") or st.get("Id")
                    if sid:
                        try:
                            full = self.get_story(str(sid)) or {}
                            items = full.get("items") if isinstance(full, dict) else []
                        except Exception:
                            items = []
                for item in items if isinstance(items, list) else []:
                    if not isinstance(item, dict):
                        continue
                    eid = str(item.get("eventId") or item.get("EventId") or "").strip()
                    if eid not in wanted:
                        continue
                    status = self._item_status_int(item)
                    if status < 1:
                        continue
                    item_id = str(item.get("id") or item.get("Id") or "").strip()
                    if not item_id:
                        continue
                    found.append(
                        {
                            "eventId": eid,
                            "eventName": str(
                                item.get("eventName")
                                or item.get("EventName")
                                or item.get("name")
                                or ""
                            ).strip(),
                            "itemId": item_id,
                            "playlistId": pl_id,
                            "playlistName": pl_name,
                            "status": status,
                            "statusLabel": self.ITEM_STATUS_LABELS.get(
                                status, str(status)
                            ),
                        }
                    )
            return found

        usages: list[dict[str, Any]] = []
        seen_items: set[str] = set()
        if pl_headers:
            workers = min(8, len(pl_headers))
            with ThreadPoolExecutor(max_workers=workers) as pool:
                for chunk in pool.map(_scan_playlist, pl_headers):
                    for u in chunk:
                        item_id = u.get("itemId") or ""
                        if item_id in seen_items:
                            continue
                        seen_items.add(str(item_id))
                        usages.append(u)
        return usages

    def summarize_loaded_events(
        self, event_ids: list[str], usages: Optional[list[dict[str, Any]]] = None
    ) -> dict[str, list[dict[str, Any]]]:
        """Сводка по ивентам: имя, externalId, плейлисты, itemIds, статус."""
        ids = [str(i).strip() for i in (event_ids or []) if str(i).strip()]
        loaded = usages if usages is not None else self.find_event_engine_usages(ids)
        meta: dict[str, dict[str, str]] = {}
        try:
            for h in self.list_events() or []:
                if not isinstance(h, dict) or not h.get("id"):
                    continue
                eid = str(h["id"])
                meta[eid] = {
                    "name": str(h.get("name") or ""),
                    "externalId": str(
                        h.get("externalId") or h.get("ExternalId") or ""
                    ),
                }
        except Exception:  # noqa: BLE001
            pass

        by_id: dict[str, dict[str, Any]] = {}
        for u in loaded:
            eid = str(u.get("eventId") or "").strip()
            if not eid:
                continue
            row = by_id.get(eid)
            if row is None:
                m = meta.get(eid) or {}
                row = {
                    "eventId": eid,
                    "eventName": u.get("eventName") or m.get("name") or "",
                    "externalId": m.get("externalId") or "",
                    "playlists": [],
                    "itemIds": [],
                    "usages": [],
                    "status": int(u.get("status") or 0),
                    "statusLabel": u.get("statusLabel") or "",
                }
                by_id[eid] = row
            if not row.get("eventName") and u.get("eventName"):
                row["eventName"] = u["eventName"]
            st = int(u.get("status") or 0)
            # Active важнее Ready, если ивент где-то в эфире.
            if st > int(row.get("status") or 0):
                row["status"] = st
                row["statusLabel"] = u.get("statusLabel") or row.get("statusLabel")
            pl = str(u.get("playlistName") or u.get("playlistId") or "").strip()
            if pl and pl not in row["playlists"]:
                row["playlists"].append(pl)
            iid = str(u.get("itemId") or "").strip()
            if iid and iid not in row["itemIds"]:
                row["itemIds"].append(iid)
            row["usages"].append(u)

        ready_events: list[dict[str, Any]] = []
        active_events: list[dict[str, Any]] = []
        for eid in ids:
            row = by_id.get(eid)
            if not row:
                continue
            if int(row.get("status") or 0) >= 3:
                active_events.append(row)
            elif int(row.get("status") or 0) >= 1:
                ready_events.append(row)
        return {
            "readyEvents": ready_events,
            "activeEvents": active_events,
            "loaded": loaded,
        }

    def unload_engine_usages(
        self, usages: list[dict[str, Any]]
    ) -> dict[str, Any]:
        """
        Выгрузить элементы только в Ready/Loading (status 1–2).

        Active (в эфире) не трогаем — такие ивенты удалять нельзя.
        Возвращает { unloaded: [itemId…], failed: [{itemId, eventId, error}], skippedActive: [...] }.
        """
        unloaded: list[str] = []
        failed: list[dict[str, str]] = []
        skipped_active: list[dict[str, Any]] = []
        for u in usages or []:
            item_id = str((u or {}).get("itemId") or "").strip()
            event_id = str((u or {}).get("eventId") or "").strip()
            if not item_id:
                continue
            status = 0
            try:
                status = int((u or {}).get("status") or 0)
            except (TypeError, ValueError):
                status = 0
            if status >= 3:
                skipped_active.append(u)
                continue
            if status < 1:
                continue
            try:
                self.unload_item(item_id)
                unloaded.append(item_id)
            except Exception as err:  # noqa: BLE001
                failed.append(
                    {
                        "itemId": item_id,
                        "eventId": event_id,
                        "error": humanize_user_error(err),
                    }
                )
        return {
            "unloaded": unloaded,
            "failed": failed,
            "skippedActive": skipped_active,
        }

    def delete_events(
        self,
        event_ids: list[str],
        *,
        unload_first: bool = False,
        loaded_usages: Optional[list[dict[str, Any]]] = None,
        unload_item_ids: Optional[list[str]] = None,
        active_event_ids: Optional[list[str]] = None,
    ) -> dict[str, Any]:
        """
        Удалить ивенты.

        Active (в эфире) никогда не удаляем. При unload_first выгружаем
        только Ready/Loading, затем удаляем остальные.

        loaded_usages / unload_item_ids / active_event_ids — из delete-preview,
        чтобы не сканировать плейлисты повторно.

        Возвращает { deleted, failed, unloaded, unloadFailed, loadedBefore, blockedActive }.
        """
        ids = [str(i).strip() for i in (event_ids or []) if str(i).strip()]
        if loaded_usages is not None:
            loaded_before = list(loaded_usages)
        elif unload_item_ids and unload_first:
            loaded_before = []
        else:
            loaded_before = []
        active_ids = {
            str(x).strip()
            for x in (active_event_ids or [])
            if str(x).strip()
        }
        for u in loaded_before:
            if int(u.get("status") or 0) >= 3 and u.get("eventId"):
                active_ids.add(str(u.get("eventId")))
        if unload_item_ids:
            wanted_items = {str(i).strip() for i in unload_item_ids if str(i).strip()}
            ready_usages = [
                u
                for u in loaded_before
                if str(u.get("itemId") or "") in wanted_items
                and 1 <= int(u.get("status") or 0) < 3
            ]
            if not ready_usages and wanted_items:
                ready_usages = [
                    {"itemId": i, "eventId": "", "status": 2} for i in wanted_items
                ]
        else:
            ready_usages = [
                u
                for u in loaded_before
                if 1 <= int(u.get("status") or 0) < 3
                and str(u.get("eventId") or "") not in active_ids
            ]

        unload_report: dict[str, Any] = {
            "unloaded": [],
            "failed": [],
            "skippedActive": [],
        }
        if unload_first and ready_usages:
            unload_report = self.unload_engine_usages(ready_usages)

        deleted: list[str] = []
        failed: list[dict[str, str]] = []
        blocked_active: list[str] = []
        for event_id in ids:
            if event_id in active_ids:
                blocked_active.append(event_id)
                failed.append(
                    {
                        "id": event_id,
                        "error": (
                            "Ивент в эфире (Active). Удалять такие нельзя — "
                            "сначала снимите его с эфира в Carrot."
                        ),
                    }
                )
                continue
            try:
                self.delete_event(event_id)
                deleted.append(event_id)
            except Exception as err:  # noqa: BLE001
                failed.append(
                    {"id": event_id, "error": humanize_user_error(err)}
                )
        return {
            "deleted": deleted,
            "failed": failed,
            "unloaded": unload_report.get("unloaded") or [],
            "unloadFailed": unload_report.get("failed") or [],
            "loadedBefore": loaded_before,
            "blockedActive": blocked_active,
        }

# ===== excel_import =====
HEADER_NAME_ALIASES = {
    "name",
    "имя",
    "название",
    "event",
    "event name",
    "имя ивента",
    "имя события",
}

_GUID_RE = re.compile(
    r"^[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12}$"
)


def _cell_str(value: Any) -> str:
    if value is None:
        return ""
    if isinstance(value, float) and value.is_integer():
        return str(int(value))
    return str(value).strip()


def is_media_type(type_name: Any) -> bool:
    return str(type_name or "").strip().lower() == "media"


def _trim_excel_rows(rows: list[list[str]]) -> list[list[str]]:
    """Убрать пустые хвосты строк и полностью пустые строки."""
    out: list[list[str]] = []
    for cells in rows:
        while cells and cells[-1] == "":
            cells.pop()
        if any(cells):
            out.append(cells)
    return out


def _read_excel_rows_openpyxl(file_bytes: bytes) -> list[list[str]]:
    """Первый лист OOXML (.xlsx / .xlsm / .xltx)."""
    wb = load_workbook(
        filename=io.BytesIO(file_bytes),
        read_only=True,
        data_only=True,
    )
    try:
        ws = wb.active
        if ws is None:
            raise ValueError("В книге нет активного листа")
        rows: list[list[str]] = []
        for row in ws.iter_rows(values_only=True):
            rows.append([_cell_str(c) for c in (row or ())])
        return _trim_excel_rows(rows)
    finally:
        wb.close()


def _read_excel_rows_xlrd(file_bytes: bytes) -> list[list[str]]:
    """Первый лист старого BIFF (.xls)."""
    try:
        book = xlrd.open_workbook(file_contents=file_bytes)
    except XLRDError as err:
        raise ValueError(str(err) or "xlrd: не удалось открыть .xls") from err
    if book.nsheets < 1:
        raise ValueError("В книге нет листов")
    sheet = book.sheet_by_index(0)
    rows: list[list[str]] = []
    for r in range(sheet.nrows):
        rows.append([_cell_str(sheet.cell_value(r, c)) for c in range(sheet.ncols)])
    return _trim_excel_rows(rows)


def _excel_format_hint(file_bytes: bytes) -> str:
    head = file_bytes[:8]
    if head.startswith(b"PK"):
        return "xlsx/xlsm"
    if head.startswith(b"\xd0\xcf\x11\xe0"):
        return "xls"
    return "unknown"


def read_excel_rows(file_bytes: bytes) -> list[list[str]]:
    """
    Прочитать первый лист Excel как матрицу строк.

    Поддерживаются:
      - .xlsx / .xlsm / .xltx (openpyxl)
      - .xls (xlrd, BIFF)

    Пустые строки в конце отбрасываются. Ячейки → строки.
    """
    if not file_bytes:
        raise ValueError("Пустой Excel-файл")

    kind = _excel_format_hint(file_bytes)
    errors: list[str] = []

    # Сначала формат по сигнатуре, потом запасной ридер.
    readers: list[tuple[str, Callable[[bytes], list[list[str]]]]]
    if kind == "xls":
        readers = [("xls", _read_excel_rows_xlrd), ("xlsx", _read_excel_rows_openpyxl)]
    else:
        readers = [("xlsx", _read_excel_rows_openpyxl), ("xls", _read_excel_rows_xlrd)]

    for _label, reader in readers:
        try:
            rows = reader(file_bytes)
            if not rows:
                raise ValueError("В Excel нет данных")
            return rows
        except ValueError as err:
            errors.append(str(err))
        except Exception as err:  # noqa: BLE001
            errors.append(str(err) or err.__class__.__name__)

    detail = "; ".join(e for e in errors if e)[:220]
    raise ValueError(
        "Не удалось открыть Excel. Нужен .xlsx, .xlsm, .xltx или .xls"
        + (f" ({detail})" if detail else "")
    )


def _looks_like_header(row: list[str]) -> bool:
    if not row:
        return False
    first = (row[0] or "").strip().lower()
    return first in HEADER_NAME_ALIASES


def name_from_first_variable(variables: Optional[list[Any]]) -> str:
    """Имя ивента из значения первой переменной (для Media — имя файла)."""
    if not variables:
        return ""
    first = variables[0] if isinstance(variables[0], dict) else None
    if not first:
        return ""
    raw = "" if first.get("value") is None else str(first.get("value")).strip()
    if not raw:
        return ""
    if is_media_type(first.get("type")):
        _aid, aname = _parse_media_value(raw)
        label = aname or _aid or raw
        return Path(str(label)).name
    return raw


def _is_digits_only_name(value: Any) -> bool:
    """True, если ячейка — непустая строка только из цифр (0-9)."""
    s = "" if value is None else str(value).strip()
    return bool(s) and s.isdigit()


def rows_to_event_drafts(
    rows: list[list[str]],
    template: dict[str, Any],
    *,
    has_header: Optional[bool] = None,
    auto_name: bool = True,
) -> dict[str, Any]:
    """
    Преобразовать строки Excel в черновики ивентов.

    Колонки:
      1 — имя ивента
      2..N-1 — значения переменных шаблона (по порядку template.variables)
      N — External id

    Если в 1-й колонке только цифры — это не имя: берём имя из следующей
    колонки, а переменные сдвигаются на один столбец вправо
    (цифровая колонка пропускается).

    Для Media-переменных в середине ожидается имя файла (не id;name).
    Если auto_name и имя пустое — берётся значение первой переменной (в т.ч. Media).
    """
    if not rows:
        raise ValueError("Нет строк для импорта")

    skip_header = has_header
    if skip_header is None:
        skip_header = _looks_like_header(rows[0])

    data_rows = rows[1:] if skip_header else rows
    var_meta = list(template.get("variables") or [])
    template_id = template.get("id") or ""
    if not template_id:
        raise ValueError("У шаблона нет id")

    drafts: list[dict[str, Any]] = []
    skipped: list[dict[str, Any]] = []

    for idx, row in enumerate(data_rows):
        excel_row = idx + (2 if skip_header else 1)
        if len(row) < 2:
            skipped.append(
                {
                    "row": excel_row,
                    "reason": "нужны минимум 2 столбца (имя и External id)",
                }
            )
            continue

        name = (row[0] or "").strip()
        external_id = row[-1]
        # Ведущая колонка из одних цифр — не имя ивента, а номер/id строки.
        if _is_digits_only_name(name):
            if len(row) < 3:
                skipped.append(
                    {
                        "row": excel_row,
                        "reason": (
                            "первая колонка только цифры — нужна следующая "
                            "колонка для имени и External id"
                        ),
                    }
                )
                continue
            name = (row[1] or "").strip()
            mid = row[2:-1]
        else:
            mid = row[1:-1]

        variables: list[dict[str, Any]] = []
        for vi, meta in enumerate(var_meta):
            nv = dict(meta)
            if vi < len(mid) and mid[vi] != "":
                nv["value"] = mid[vi]
            else:
                nv["value"] = (
                    meta.get("value")
                    if meta.get("value") not in (None, "")
                    else (meta.get("defaultValue") or "")
                )
            variables.append(nv)

        if not name and auto_name:
            name = name_from_first_variable(variables)
        if not name:
            skipped.append(
                {
                    "row": excel_row,
                    "reason": (
                        "пустое имя и пустая первая переменная"
                        if auto_name
                        else "пустое имя"
                    ),
                }
            )
            continue

        drafts.append(
            {
                "name": name,
                "externalId": external_id,
                "templateId": template_id,
                "contentId": template.get("contentId") or "",
                "templateTypeInt": template.get("templateTypeInt"),
                "state": template.get("defaultInState") or "IN",
                "comment": "",
                "variables": variables,
                "_excelRow": excel_row,
            }
        )

    return {
        "drafts": drafts,
        "skipped": skipped,
        "headerSkipped": bool(skip_header),
        "variableCount": len(var_meta),
        "variableNames": [v.get("name") or "" for v in var_meta],
        "mediaVarIndexes": [
            i for i, v in enumerate(var_meta) if is_media_type(v.get("type"))
        ],
    }


def _norm_name(name: str) -> str:
    base = os.path.basename(str(name or "").strip())
    base = base.strip().strip("\"'«»").strip()
    return base.lower()


def _parse_media_value(raw: str) -> tuple[str, str]:
    s = str(raw or "").strip()
    if not s:
        return "", ""
    if ";" in s:
        aid, aname = s.split(";", 1)
        return aid.strip(), aname.strip()
    return s, ""


def index_assets_by_name(assets: list[dict[str, Any]]) -> dict[str, dict[str, Any]]:
    """Индекс ассетов по имени файла (lower) и stem без расширения."""
    index: dict[str, dict[str, Any]] = {}
    for asset in assets or []:
        name = str(asset.get("name") or "").strip()
        if not name:
            continue
        key = _norm_name(name)
        index.setdefault(key, asset)
        stem = Path(key).stem
        if stem and stem not in index:
            index[stem] = asset
    return index


def find_local_media_file(folder: str, filename: str) -> Optional[Path]:
    """
    Найти файл в папке (и во всех вложенных) по имени с расширением или без.

    Только внутри folder (path traversal блокируется).
    """
    root = Path(folder).expanduser()
    if not root.is_dir():
        raise ValueError(f"Папка медиа не найдена: {folder}")

    root_resolved = root.resolve()
    wanted = os.path.basename(str(filename or "").strip())
    if not wanted or wanted in (".", ".."):
        return None

    def _inside(path: Path) -> bool:
        try:
            path.resolve().relative_to(root_resolved)
            return True
        except ValueError:
            return False

    # Точное имя: сначала в корне, затем рекурсивно.
    direct = (root / wanted).resolve()
    if direct.is_file() and _inside(direct):
        return direct
    for path in sorted(root_resolved.rglob(wanted)):
        if path.is_file() and _inside(path):
            return path

    # Без расширения — первое совпадение по stem (включая вложенные).
    stem = Path(wanted).stem.lower()
    if not stem:
        return None
    for path in sorted(root_resolved.rglob("*")):
        if path.is_file() and path.stem.lower() == stem and _inside(path):
            return path
    return None


def media_files_needed(
    drafts: list[dict[str, Any]], assets: list[dict[str, Any]]
) -> list[str]:
    """Имена медиафайлов из Excel, которых ещё нет в Carrot (их надо залить)."""
    index = index_assets_by_name(assets)
    out: dict[str, str] = {}
    for draft in drafts:
        for var in draft.get("variables") or []:
            if not is_media_type(var.get("type")):
                continue
            raw = "" if var.get("value") is None else str(var.get("value")).strip()
            if not raw:
                continue
            aid, aname = _parse_media_value(raw)
            if aid and _GUID_RE.match(aid):
                continue
            filename = aname or aid or raw
            key = _norm_name(filename)
            if index.get(key) or index.get(Path(key).stem):
                continue
            out.setdefault(key, Path(key).name)
    return list(out.values())


def resolve_media_in_drafts(
    drafts: list[dict[str, Any]],
    *,
    assets: list[dict[str, Any]],
    media_folder: Optional[str] = None,
    media_files: Optional[dict[str, bytes]] = None,
    upload_file: Optional[Callable[[bytes, str], dict[str, Any]]] = None,
    upload_workers: int = 4,
) -> dict[str, Any]:
    """
    Для Media-переменных: значение из Excel = имя файла.

    1) если уже «guid;name» — оставить
    2) если ассет с таким именем есть в Carrot — подставить id;name
    3) иначе взять из media_files (имя → bytes) или media_folder и upload_file(...)

    Уникальные файлы заливаются параллельно (upload_workers), если
    upload_file потокобезопасен (CarrotClient.upload_asset — да).
    """
    index = index_assets_by_name(assets)
    resolved = 0
    reused = 0
    missing: list[dict[str, Any]] = []
    folder = (media_folder or "").strip() or None
    files_by_name: dict[str, bytes] = {}
    if media_files:
        for fname, blob in media_files.items():
            if not fname or blob is None:
                continue
            files_by_name[_norm_name(Path(str(fname)).name)] = bytes(blob)
            stem = _norm_name(Path(str(fname)).stem)
            files_by_name.setdefault(stem, bytes(blob))

    # key -> job; waiting — переменные, ждущие этого upload
    pending: dict[str, dict[str, Any]] = {}
    waiting: list[tuple[str, dict[str, Any], Any, str]] = []

    for draft in drafts:
        excel_row = draft.get("_excelRow")
        for var in draft.get("variables") or []:
            if not is_media_type(var.get("type")):
                continue
            raw = "" if var.get("value") is None else str(var.get("value")).strip()
            if not raw:
                continue

            aid, aname = _parse_media_value(raw)
            if aid and _GUID_RE.match(aid):
                if aname:
                    var["value"] = f"{aid};{aname}"
                else:
                    var["value"] = aid
                resolved += 1
                continue

            filename = aname or aid or raw
            key = _norm_name(filename)
            hit = index.get(key) or index.get(Path(key).stem)
            if hit and hit.get("id"):
                var["value"] = f"{hit['id']};{hit.get('name') or filename}"
                resolved += 1
                reused += 1
                continue

            if upload_file is None:
                missing.append(
                    {
                        "row": excel_row,
                        "variable": var.get("name"),
                        "file": filename,
                        "reason": "нет обработчика загрузки",
                    }
                )
                continue

            upload_name = Path(filename).name
            blob = files_by_name.get(key) or files_by_name.get(
                _norm_name(Path(key).stem)
            )
            local_path: Optional[Path] = None
            if blob is None:
                if not folder:
                    missing.append(
                        {
                            "row": excel_row,
                            "variable": var.get("name"),
                            "file": filename,
                            "reason": "медиа нет в Carrot; выбери папку в Настройках",
                        }
                    )
                    continue
                try:
                    local_path = find_local_media_file(folder, filename)
                except ValueError as err:
                    missing.append(
                        {
                            "row": excel_row,
                            "variable": var.get("name"),
                            "file": filename,
                            "reason": str(err),
                        }
                    )
                    continue
                if local_path is None:
                    missing.append(
                        {
                            "row": excel_row,
                            "variable": var.get("name"),
                            "file": filename,
                            "reason": f"файл не найден в папке {folder}",
                        }
                    )
                    continue
                upload_name = local_path.name

            if key not in pending:
                pending[key] = {
                    "blob": blob,
                    "path": str(local_path) if local_path is not None else None,
                    "upload_name": upload_name,
                }
            waiting.append((key, var, excel_row, filename))

    uploaded_by_key: dict[str, dict[str, Any]] = {}
    upload_errors: dict[str, str] = {}

    def _do_upload(job_key: str, job: dict[str, Any]) -> tuple[str, Optional[dict[str, Any]], str]:
        try:
            data = job.get("blob")
            if data is None and job.get("path"):
                data = Path(job["path"]).read_bytes()
            if not data:
                return job_key, None, "пустой файл для загрузки"
            assert upload_file is not None
            asset = upload_file(bytes(data), str(job["upload_name"]))
            return job_key, asset, ""
        except Exception as err:  # noqa: BLE001
            return job_key, None, str(err) or "ошибка загрузки"

    if pending and upload_file is not None:
        workers = min(max(1, int(upload_workers) or 1), len(pending))
        with ThreadPoolExecutor(max_workers=workers) as pool:
            futs = [
                pool.submit(_do_upload, job_key, job)
                for job_key, job in pending.items()
            ]
            for fut in as_completed(futs):
                job_key, asset, err_msg = fut.result()
                if asset is None or not asset.get("id"):
                    upload_errors[job_key] = err_msg or "не удалось загрузить"
                    continue
                uploaded_by_key[job_key] = asset
                aname = asset.get("name") or pending[job_key]["upload_name"]
                index[_norm_name(aname)] = asset
                stem = Path(_norm_name(aname)).stem
                if stem:
                    index.setdefault(stem, asset)

    for job_key, var, excel_row, filename in waiting:
        asset = uploaded_by_key.get(job_key)
        if not asset or not asset.get("id"):
            missing.append(
                {
                    "row": excel_row,
                    "variable": var.get("name"),
                    "file": filename,
                    "reason": upload_errors.get(job_key) or "не удалось загрузить",
                }
            )
            continue
        name = asset.get("name") or pending.get(job_key, {}).get("upload_name") or filename
        var["value"] = f"{asset['id']};{name}"
        resolved += 1

    return {
        "resolved": resolved,
        "uploaded": len(uploaded_by_key),
        "reused": reused,
        "missing": missing,
        "warnings": missing,
        "ok": not missing,
    }


__all__ = [
    "CarrotClient",
    "CarrotError",
    "ERROR_NAMES",
    "MEDIA_ROOT_FOLDER_ID",
    "decode_carrot_text",
    "humanize_user_error",
    "read_excel_rows",
    "rows_to_event_drafts",
    "resolve_media_in_drafts",
    "name_from_first_variable",
    "is_media_type",
]
