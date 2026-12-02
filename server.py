"""Local file storage served by Python's standard-library HTTP server."""

import argparse
from configparser import ConfigParser, Error as ConfigError
from datetime import datetime, timezone
import errno
from hmac import compare_digest, digest
from hashlib import pbkdf2_hmac
from http.cookies import CookieError, SimpleCookie
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from io import BufferedReader, RawIOBase
from ipaddress import IPv4Address, IPv4Network
import json
import os
from pathlib import Path
import re
from secrets import token_bytes
import shutil
import socket
from socketserver import TCPServer
import stat
import subprocess
import tempfile
from threading import Event, Lock
from time import monotonic, sleep, time
from urllib.parse import parse_qs, quote, urlsplit
import webbrowser
from zipfile import ZipFile, ZIP_DEFLATED

from server_control import ServerControl


PROJECT = Path(__file__).resolve().parent
CONFIG_PATH = PROJECT / "config.ini"
DEFAULT_PORT = 8000
DELETE_HASH_ITERATIONS = 600_000
ASSETS = {
    "/": ("index.html", "text/html; charset=utf-8"),
    "/style.css": ("style.css", "text/css; charset=utf-8"),
    "/app.js": ("app.js", "text/javascript; charset=utf-8"),
}
LOGIN_ASSETS = {
    "/login": ("login.html", "text/html; charset=utf-8"),
    "/login.css": ("login.css", "text/css; charset=utf-8"),
    "/login.js": ("login.js", "text/javascript; charset=utf-8"),
    "/style.css": ASSETS["/style.css"],
}
SESSION_COOKIE = "filedock_session"
SESSION_SECONDS = 12 * 60 * 60
CONFIG_ERROR = "Проверьте логин и пароль в config.ini на компьютере с FileDock."
TEMP_PREFIX = ".filedock-upload-"
BUFFER_SIZE = 1024 * 1024
SOCKET_POLL_SECONDS = 0.25
SOCKET_IDLE_SECONDS = 60
INVALID_FILENAME = re.compile(r'[<>:"/\\|?*\x00-\x1f\x7f\ud800-\udfff]')
WINDOWS_DEVICE = re.compile(r"(?:CON|CONIN\$|CONOUT\$|PRN|AUX|NUL|COM[1-9¹²³]|LPT[1-9¹²³])", re.I)
LAN_NETWORKS = tuple(IPv4Network(network) for network in ("10.0.0.0/8", "172.16.0.0/12", "192.168.0.0/16"))
FILE_ACTIONS = {"/api/mkdir", "/api/rename", "/api/move", "/api/delete"}
GROUP_ACTIONS = {"/api/bulk-move", "/api/bulk-delete", "/api/zip"}
IMAGE_TYPES = {
    ".png": "image/png", ".jpg": "image/jpeg", ".jpeg": "image/jpeg",
    ".gif": "image/gif", ".webp": "image/webp", ".avif": "image/avif",
    ".bmp": "image/bmp", ".ico": "image/x-icon", ".svg": "image/svg+xml",
}
TEXT_TYPES = {".txt", ".md", ".log", ".csv", ".tsv", ".json", ".xml", ".yaml", ".yml", ".ini", ".toml", ".py", ".js", ".html", ".css", ".sh", ".bat", ".cmd"}
PREVIEW_BYTES = 512 * 1024
SEARCH_LIMIT = 1500
PDF_ASSETS = {
    ".mjs": "text/javascript; charset=utf-8", ".js": "text/javascript; charset=utf-8",
    ".bcmap": "application/octet-stream", ".pfb": "application/octet-stream",
    ".ttf": "font/ttf", ".wasm": "application/wasm",
}


class StorageError(Exception):
    def __init__(self, status, message):
        super().__init__(message)
        self.status = status


def valid_name(name):
    return (
        isinstance(name, str)
        and bool(name)
        and not name.endswith((".", " "))
        and not name.casefold().startswith(TEMP_PREFIX)
        and not INVALID_FILENAME.search(name)
        and not WINDOWS_DEVICE.fullmatch(name.split(".", 1)[0].rstrip(" "))
    )


def require_name(name):
    if not valid_name(name):
        raise StorageError(HTTPStatus.BAD_REQUEST, "Недопустимое имя файла или папки.")
    return name


def storage_stat(path):
    details = path.stat(follow_symlinks=False)
    attributes = getattr(details, "st_file_attributes", 0)
    if attributes & stat.FILE_ATTRIBUTE_REPARSE_POINT or not (
        stat.S_ISDIR(details.st_mode) or stat.S_ISREG(details.st_mode)
    ):
        raise FileNotFoundError(path)
    return details


def storage_folder(root, relative):
    parts = relative_parts(relative)
    folder = root
    details = folder_stat(folder)
    for part in parts:
        folder /= part
        details = folder_stat(folder)
    return folder, details


def relative_parts(relative):
    if not isinstance(relative, str):
        raise StorageError(HTTPStatus.BAD_REQUEST, "Недопустимый путь к папке.")
    parts = relative.split("/") if relative else ()
    if any(not valid_name(part) for part in parts):
        raise StorageError(HTTPStatus.BAD_REQUEST, "Недопустимый путь к папке.")
    return parts


def folder_stat(path):
    details = storage_stat(path)
    if not stat.S_ISDIR(details.st_mode):
        raise FileNotFoundError(path)
    return details


def entry_info(path):
    details = storage_stat(path)
    is_folder = stat.S_ISDIR(details.st_mode)
    return {
        "name": path.name,
        "type": "directory" if is_folder else "file",
        "size": 0 if is_folder else details.st_size,
        "modified": datetime.fromtimestamp(details.st_mtime, timezone.utc).isoformat(timespec="milliseconds"),
    }


def relocate(item, target):
    if item.parent == target.parent and item.name == target.name:
        return
    if os.path.lexists(target):
        # A case-only rename resolves to the original entry on Windows.
        if item != target or not os.path.samestat(storage_stat(item), storage_stat(target)):
            raise FileExistsError(target)
    item.rename(target)


class FileDockServer(ThreadingHTTPServer):
    allow_reuse_address = os.name != "nt"
    daemon_threads = False

    def __init__(self, address, storage, auth_config=None):
        self.storage = storage
        self.publish_lock = Lock()
        self.connection_lock = Lock()
        self.connections = set()
        self.stopping = Event()
        self.stop_marker = None
        self.auth_config = auth_config
        self.session_key = token_bytes(32)
        super().__init__(address, FileDockHandler)
        hosts = {address[0]}
        if address[0] == "127.0.0.1":
            hosts.add("localhost")
        port = self.server_port
        self.allowed_hosts = {f"{host}:{port}" for host in hosts}
        if port == 80:
            self.allowed_hosts.update(hosts)

    def server_bind(self):
        if os.name == "nt":
            self.socket.setsockopt(socket.SOL_SOCKET, socket.SO_EXCLUSIVEADDRUSE, 1)
        TCPServer.server_bind(self)
        self.server_name, self.server_port = self.server_address[:2]

    def process_request(self, request, client_address):
        with self.connection_lock:
            self.connections.add(request)
        super().process_request(request, client_address)

    def shutdown_request(self, request):
        try:
            super().shutdown_request(request)
        finally:
            with self.connection_lock:
                self.connections.discard(request)

    def service_actions(self):
        if self.stop_marker is not None and self.stop_marker.exists():
            raise StopRequested

    def close_connections(self):
        self.stopping.set()
        with self.connection_lock:
            connections = tuple(self.connections)
        for connection in connections:
            try:
                connection.shutdown(socket.SHUT_RDWR)
            except OSError:
                pass

    def publish(self, temporary_path, name, relative, original_folder):
        stem, suffix = os.path.splitext(name)
        with self.publish_lock:
            try:
                folder, details = storage_folder(self.storage, relative)
            except FileNotFoundError:
                raise StorageError(HTTPStatus.CONFLICT, "Папка назначения изменилась во время загрузки.") from None
            if not os.path.samestat(details, original_folder):
                raise StorageError(HTTPStatus.CONFLICT, "Папка назначения изменилась во время загрузки.")
            destination = folder / name
            index = 2
            while os.path.lexists(destination):
                destination = folder / f"{stem} ({index}){suffix}"
                index += 1
            temporary_path.rename(destination)
            return entry_info(destination)


class ConnectionStream(RawIOBase):
    """Keep socket operations interruptible even when a Windows peer goes idle."""

    def __init__(self, connection, stopping):
        super().__init__()
        self.connection = connection
        self.stopping = stopping

    def readable(self):
        return True

    def writable(self):
        return True

    def readinto(self, buffer):
        deadline = monotonic() + SOCKET_IDLE_SECONDS
        while not self.stopping.is_set():
            try:
                return self.connection.recv_into(buffer)
            except TimeoutError:
                if monotonic() >= deadline:
                    raise
        return 0

    def write(self, data):
        remaining = memoryview(data)
        deadline = monotonic() + SOCKET_IDLE_SECONDS
        while remaining:
            if self.stopping.is_set():
                raise BrokenPipeError("FileDock is stopping")
            try:
                sent = self.connection.send(remaining)
            except TimeoutError:
                if monotonic() >= deadline:
                    raise
                continue
            if sent == 0:
                raise BrokenPipeError("Client closed the connection")
            remaining = remaining[sent:]
        return len(data)


class FileDockHandler(BaseHTTPRequestHandler):
    def setup(self):
        self.connection = self.request
        self.connection.settimeout(SOCKET_POLL_SECONDS)
        self.rfile = BufferedReader(ConnectionStream(self.connection, self.server.stopping))
        self.wfile = ConnectionStream(self.connection, self.server.stopping)

    def do_GET(self):
        self.serve(send_body=True)

    def do_HEAD(self):
        self.serve(send_body=False)

    def serve(self, send_body):
        if not self.check_host():
            return
        route = self.route()
        if route is None:
            return
        try:
            if route.path in LOGIN_ASSETS:
                if route.path == "/login" and self.server.auth_config is None:
                    self.redirect("/")
                    return
                asset, content_type = LOGIN_ASSETS[route.path]
                self.send_file(PROJECT / "web" / asset, content_type, send_body)
                return
            if not self.require_session(redirect=route.path in {"/", "/api/download"}):
                return
            if route.path in ASSETS:
                asset, content_type = ASSETS[route.path]
                self.send_file(PROJECT / "web" / asset, content_type, send_body)
            elif route.path.startswith("/pdfjs/"):
                parts = relative_parts(route.path.removeprefix("/pdfjs/"))
                asset = Path(*parts)
                content_type = PDF_ASSETS.get(asset.suffix)
                if content_type is None:
                    raise FileNotFoundError(asset)
                self.send_file(PROJECT / "web" / "pdfjs" / asset, content_type, send_body)
            elif route.path == "/api/files":
                query = self.query_parameters(route.query)
                relative = self.query_value(query, "path", "")
                self.send_json(HTTPStatus.OK, self.list_folder(relative), send_body)
            elif route.path in {"/api/download", "/api/preview"}:
                query = self.query_parameters(route.query)
                relative = self.query_value(query, "path", "")
                name = require_name(self.query_value(query, "name"))
                if route.path == "/api/preview":
                    self.preview(relative, name, send_body)
                else:
                    self.download(relative, name, send_body)
            elif route.path == "/api/search":
                query = self.query_parameters(route.query)
                term = self.query_value(query, "q", "").strip().casefold()
                self.send_json(HTTPStatus.OK, self.search_storage(term), send_body)
            elif route.path == "/api/sizes":
                self.send_json(HTTPStatus.OK, self.storage_sizes(), send_body)
            else:
                self.fail(HTTPStatus.NOT_FOUND, "Страница не найдена.")
        except (BrokenPipeError, ConnectionResetError, TimeoutError):
            self.close_connection = True
        except StorageError as error:
            self.fail(error.status, str(error))
        except FileNotFoundError:
            self.fail(HTTPStatus.NOT_FOUND, "Файл или папка не найдены.")
        except PermissionError:
            self.fail(HTTPStatus.FORBIDDEN, "Нет доступа к файлу или папке.")
        except OSError:
            self.fail(HTTPStatus.INTERNAL_SERVER_ERROR, "Не удалось прочитать файлы.")

    def list_folder(self, relative):
        files = []
        with self.server.publish_lock:
            folder, _ = storage_folder(self.server.storage, relative)
            for item in folder.iterdir():
                if valid_name(item.name):
                    try:
                        files.append(entry_info(item))
                    except (FileNotFoundError, PermissionError):
                        continue
        return {"path": relative, "files": files}

    def download(self, relative, name, send_body):
        with self.open_entry(relative, name) as source:
            self.send_stream(source, "application/octet-stream", send_body, download_name=name)

    def open_entry(self, relative, name):
        with self.server.publish_lock:
            folder, _ = storage_folder(self.server.storage, relative)
            item = folder / name
            if not stat.S_ISREG(storage_stat(item).st_mode):
                raise FileNotFoundError(item)
            return item.open("rb")

    def preview(self, relative, name, send_body):
        extension = Path(name).suffix.lower()
        content_type = IMAGE_TYPES.get(extension)
        if extension == ".pdf":
            content_type = "application/pdf"
        with self.open_entry(relative, name) as source:
            if content_type is not None:
                self.send_stream(source, content_type, send_body, preview=True)
            elif extension in TEXT_TYPES:
                sample = source.read(PREVIEW_BYTES + 1)
                data = sample[:PREVIEW_BYTES]
                if data.startswith((b"\xff\xfe", b"\xfe\xff")):
                    content = data.decode("utf-16", errors="replace")
                else:
                    try:
                        content = data.decode("utf-8-sig")
                    except UnicodeDecodeError as error:
                        encoding = "utf-8" if error.reason == "unexpected end of data" else "cp1251"
                        content = data.decode(encoding, errors="replace")
                self.send_json(HTTPStatus.OK, {"text": content, "truncated": len(sample) > PREVIEW_BYTES}, send_body)
            else:
                self.fail(HTTPStatus.UNSUPPORTED_MEDIA_TYPE, "Предпросмотр этого формата недоступен.")

    def walk_storage(self):
        folders = [""]
        while folders and not self.server.stopping.is_set():
            relative = folders.pop()
            try:
                listing = self.list_folder(relative)["files"]
            except (FileNotFoundError, PermissionError):
                continue
            for item in listing:
                if item["type"] == "directory":
                    folders.append(f"{relative}/{item['name']}" if relative else item["name"])
            yield relative, listing

    def storage_sizes(self):
        sizes = {}
        for relative, listing in self.walk_storage():
            sizes[relative] = sum(item["size"] for item in listing if item["type"] == "file")
        for relative in reversed(sizes):
            if relative:
                parent = relative.rpartition("/")[0]
                sizes[parent] += sizes[relative]
        return {"total": sizes.pop("", 0), "folders": sizes}

    def search_storage(self, term):
        entries = []
        if not term:
            return {"files": entries, "truncated": False}
        for relative, listing in self.walk_storage():
            for item in listing:
                if term in item["name"].casefold():
                    if len(entries) >= SEARCH_LIMIT:
                        return {"files": entries, "truncated": True}
                    entries.append({"path": relative, **item})
        return {"files": entries, "truncated": False}

    def do_POST(self):
        if not self.check_host():
            return
        route = self.route()
        if route is None:
            return
        origin = self.headers.get("Origin")
        if origin is not None and origin != f"http://{self.headers['Host'].lower()}":
            self.fail(HTTPStatus.FORBIDDEN, "Откройте FileDock по адресу из окна сервера и повторите попытку.")
            return
        if route.path == "/api/login" and self.server.auth_config is not None:
            self.login()
            return
        if route.path != "/api/upload" and route.path not in FILE_ACTIONS | GROUP_ACTIONS:
            self.fail(HTTPStatus.NOT_FOUND, "Страница не найдена.")
            return
        if not self.require_session():
            return
        if route.path in FILE_ACTIONS:
            self.change_files(route.path)
        elif route.path in GROUP_ACTIONS:
            self.group_action(route.path)
        else:
            self.upload(route.query)

    def selected_entries(self, payload):
        entries = payload.get("entries")
        if not isinstance(entries, list) or not entries or len(entries) > SEARCH_LIMIT:
            raise StorageError(HTTPStatus.BAD_REQUEST, "Выберите от 1 до 1500 объектов.")
        selected = {}
        for entry in entries:
            if not isinstance(entry, dict):
                raise StorageError(HTTPStatus.BAD_REQUEST, "Некорректный выбор файлов.")
            relative = entry.get("path", "")
            name = require_name(entry.get("name"))
            parts = relative_parts(relative)
            selected.setdefault(Path(*parts, name), (relative, name))
        return selected

    def group_action(self, action):
        try:
            payload = self.read_json("Некорректный выбор файлов.", max_bytes=2 * 1024 * 1024)
            if action == "/api/bulk-delete":
                verify_deletion_password(payload.get("password"))
            selected = self.selected_entries(payload)
            if action == "/api/zip":
                self.archive_selection(selected)
                return
            deleting = action == "/api/bulk-delete"
            single = "/api/delete" if deleting else "/api/move"
            if not deleting:
                relative_parts(payload.get("destination"))
            entries = sorted(selected, key=lambda item: len(item.parts), reverse=deleting)
            errors = []
            completed = 0
            with self.server.publish_lock:
                for item in entries:
                    if self.server.stopping.is_set():
                        break
                    if not deleting and any(parent in selected for parent in item.parents):
                        continue
                    relative, name = selected[item]
                    try:
                        folder, _ = storage_folder(self.server.storage, relative)
                        self.apply_change(single, payload, folder / name)
                    except (OSError, StorageError) as error:
                        errors.append({"path": relative, "name": name, "error": self.group_error(error)})
                    else:
                        completed += 1
            self.send_json(HTTPStatus.OK, {"completed": completed, "errors": errors})
        except StorageError as error:
            self.fail(error.status, str(error))
        except (ConnectionError, TimeoutError):
            self.close_connection = True
        except FileNotFoundError:
            self.fail(HTTPStatus.NOT_FOUND, "Один из выбранных файлов или каталогов не найден.")
        except OSError as error:
            self.fail(HTTPStatus.INTERNAL_SERVER_ERROR, self.group_error(error))

    @staticmethod
    def group_error(error):
        if isinstance(error, StorageError):
            return str(error)
        if isinstance(error, FileExistsError):
            return "Такое имя уже занято."
        if isinstance(error, FileNotFoundError):
            return "Файл или папка не найдены."
        if isinstance(error, PermissionError):
            return "Нет доступа к файлу или папке."
        if error.errno == errno.ENOSPC:
            return "На диске не хватает места."
        return "Не удалось выполнить операцию."

    def archive_selection(self, selected):
        roots = [item for item in selected if not any(parent in selected for parent in item.parents)]
        base = Path(os.path.commonpath([item.parent for item in roots]))
        name = roots[0].name + ".zip" if len(roots) == 1 else "FileDock.zip"
        with tempfile.TemporaryFile(dir=self.server.storage, prefix=TEMP_PREFIX) as temporary:
            with ZipFile(temporary, "w", compression=ZIP_DEFLATED, compresslevel=3) as archive:
                pending = [(selected[item], item.relative_to(base).as_posix()) for item in roots]
                while pending:
                    if self.server.stopping.is_set():
                        raise ConnectionAbortedError
                    (relative, title), arcname = pending.pop()
                    with self.server.publish_lock:
                        folder, _ = storage_folder(self.server.storage, relative)
                        info = entry_info(folder / title)
                        source = None if info["type"] == "directory" else (folder / title).open("rb")
                    if source is None:
                        inner = f"{relative}/{title}" if relative else title
                        archive.writestr(arcname + "/", b"")
                        entries = self.list_folder(inner)["files"]
                        pending.extend(((inner, item["name"]), f"{arcname}/{item['name']}") for item in entries)
                    else:
                        with source, archive.open(arcname, "w", force_zip64=True) as destination:
                            while data := source.read(BUFFER_SIZE):
                                if self.server.stopping.is_set():
                                    raise ConnectionAbortedError
                                destination.write(data)
            temporary.seek(0)
            self.send_stream(temporary, "application/zip", True, download_name=name)

    def change_files(self, action):
        try:
            payload = self.read_json("Некорректные данные запроса.")
            if action == "/api/delete":
                verify_deletion_password(payload.get("password"))
            name = require_name(payload.get("name"))
            relative = payload.get("path", "")
            with self.server.publish_lock:
                folder, _ = storage_folder(self.server.storage, relative)
                item = folder / name
                self.apply_change(action, payload, item)
            status = HTTPStatus.CREATED if action == "/api/mkdir" else HTTPStatus.OK
            self.send_json(status, {"ok": True})
        except (ConnectionError, TimeoutError):
            self.close_connection = True
        except StorageError as error:
            self.fail(error.status, str(error))
        except FileExistsError:
            self.fail(HTTPStatus.CONFLICT, "Файл или папка с таким именем уже существуют.")
        except FileNotFoundError:
            self.fail(HTTPStatus.NOT_FOUND, "Файл или папка не найдены.")
        except PermissionError:
            self.fail(HTTPStatus.FORBIDDEN, "Нет доступа к файлу или папке.")
        except OSError:
            self.fail(HTTPStatus.INTERNAL_SERVER_ERROR, "Не удалось изменить файл или папку.")

    def apply_change(self, action, payload, item):
        if action == "/api/mkdir":
            item.mkdir()
            return

        is_folder = stat.S_ISDIR(storage_stat(item).st_mode)
        if action == "/api/delete":
            if is_folder:
                try:
                    item.rmdir()
                except OSError as error:
                    if error.errno not in {errno.ENOTEMPTY, errno.EEXIST} and getattr(error, "winerror", None) != 145:
                        raise
                    raise StorageError(HTTPStatus.CONFLICT, "Очистите папку перед удалением.") from None
            else:
                item.unlink()
        elif action == "/api/rename":
            relocate(item, item.with_name(require_name(payload.get("newName"))))
        elif action == "/api/move":
            destination, _ = storage_folder(self.server.storage, payload.get("destination"))
            if is_folder and (item == destination or item in destination.parents):
                raise StorageError(HTTPStatus.BAD_REQUEST, "Нельзя переместить папку в саму себя или её подпапку.")
            relocate(item, destination / item.name)

    def upload(self, raw_query):
        lengths = self.headers.get_all("Content-Length", [])
        if len(lengths) != 1 or not re.fullmatch(r"[0-9]{1,19}", lengths[0]) or "Transfer-Encoding" in self.headers:
            self.fail(HTTPStatus.BAD_REQUEST, "Размер файла не указан.")
            return
        if self.headers.get_content_type() != "application/octet-stream":
            self.fail(HTTPStatus.UNSUPPORTED_MEDIA_TYPE, "Не удалось прочитать данные файла.")
            return

        size = int(lengths[0])
        temporary_path = None
        try:
            query = self.query_parameters(raw_query)
            name = require_name(self.query_value(query, "name"))
            relative = self.query_value(query, "path", "")
            with self.server.publish_lock:
                _, original_folder = storage_folder(self.server.storage, relative)
            if size > shutil.disk_usage(self.server.storage).free:
                self.fail(HTTPStatus.INSUFFICIENT_STORAGE, "На диске не хватает места.")
                return
            with tempfile.NamedTemporaryFile(
                dir=self.server.storage, prefix=TEMP_PREFIX, delete=False
            ) as temporary:
                temporary_path = Path(temporary.name)
                remaining = size
                while remaining:
                    block = self.rfile.read(min(BUFFER_SIZE, remaining))
                    if not block:
                        self.fail(HTTPStatus.BAD_REQUEST, "Соединение прервалось при загрузке.")
                        return
                    temporary.write(block)
                    remaining -= len(block)
            saved = self.server.publish(temporary_path, name, relative, original_folder)
            temporary_path = None
        except (BrokenPipeError, ConnectionResetError, TimeoutError):
            self.close_connection = True
            return
        except StorageError as error:
            self.fail(error.status, str(error))
            return
        except FileNotFoundError:
            self.fail(HTTPStatus.NOT_FOUND, "Папка назначения не найдена.")
            return
        except PermissionError:
            self.fail(HTTPStatus.FORBIDDEN, "Нет доступа к папке назначения.")
            return
        except OSError:
            self.fail(HTTPStatus.INTERNAL_SERVER_ERROR, "Не удалось сохранить файл. Проверьте имя файла, место на диске и доступ к папке.")
            return
        finally:
            if temporary_path is not None:
                try:
                    temporary_path.unlink(missing_ok=True)
                except OSError as error:
                    self.log_error("Could not remove partial upload: %s", error)
        try:
            self.send_json(HTTPStatus.CREATED, saved)
        except (BrokenPipeError, ConnectionResetError, TimeoutError):
            self.close_connection = True

    def check_host(self):
        hosts = self.headers.get_all("Host", [])
        if len(hosts) != 1 or hosts[0].lower() not in self.server.allowed_hosts:
            self.fail(HTTPStatus.FORBIDDEN, "Откройте FileDock по адресу из окна сервера.")
            return False
        return True

    def login(self):
        try:
            payload = self.read_json("Введите логин и пароль.", "Не удалось прочитать данные для входа.")
            username = payload["username"].strip()
            password = payload["password"]
            if not isinstance(password, str):
                raise ValueError("Expected a string")
            entered = json.dumps((username, password)).encode("ascii")
        except StorageError as error:
            self.fail(error.status, str(error))
            return
        except (ValueError, TypeError, AttributeError, KeyError):
            self.fail(HTTPStatus.BAD_REQUEST, "Введите логин и пароль.")
            return
        except (ConnectionError, TimeoutError):
            self.close_connection = True
            return
        try:
            credentials = read_credentials(self.server.auth_config)
        except (OSError, ValueError):
            self.fail(HTTPStatus.SERVICE_UNAVAILABLE, CONFIG_ERROR)
            return
        if not compare_digest(entered, json.dumps(credentials).encode("ascii")):
            self.fail(HTTPStatus.UNAUTHORIZED, "Логин или пароль не совпадают с настройками FileDock.")
            return
        expires = str(int(time()) + SESSION_SECONDS)
        token = f"{expires}.{self.sign_session(credentials, expires)}"
        cookie = f"{SESSION_COOKIE}={token}; Max-Age={SESSION_SECONDS}; Path=/; HttpOnly; SameSite=Lax"
        self.send_json(HTTPStatus.OK, {"ok": True}, set_cookie=cookie)

    def sign_session(self, credentials, expires):
        message = json.dumps((credentials, expires)).encode("ascii")
        return digest(self.server.session_key, message, "sha256").hex()

    def require_session(self, redirect=False):
        config = self.server.auth_config
        if config is None:
            return True
        if self.session_is_valid(config):
            return True
        if redirect:
            self.redirect("/login")
        else:
            self.fail(HTTPStatus.UNAUTHORIZED, "Войдите в FileDock.")
        return False

    def session_is_valid(self, config):
        try:
            cookies = SimpleCookie(self.headers.get("Cookie", ""))
            session = cookies.get(SESSION_COOKIE)
            if session is None:
                return False
            expires, separator, signature = session.value.partition(".")
            if not separator or not re.fullmatch(r"[0-9]{1,12}", expires) or not re.fullmatch(r"[0-9a-f]{64}", signature):
                return False
            if int(expires) <= time():
                return False
            credentials = read_credentials(config)
            return compare_digest(signature, self.sign_session(credentials, expires))
        except (CookieError, OSError, ValueError):
            return False

    def redirect(self, path):
        self.send_headers(HTTPStatus.SEE_OTHER, "text/plain; charset=utf-8", 0)
        self.send_header("Location", path)
        self.end_headers()

    def route(self):
        try:
            route = urlsplit(self.path)
            if route.scheme or route.netloc:
                raise ValueError("Expected an origin-form request")
            return route
        except ValueError:
            self.fail(HTTPStatus.BAD_REQUEST, "Некорректный адрес.")
            return None

    @staticmethod
    def query_parameters(query):
        try:
            return parse_qs(query, keep_blank_values=True, errors="strict", max_num_fields=4)
        except ValueError:
            raise StorageError(HTTPStatus.BAD_REQUEST, "Некорректные параметры запроса.") from None

    @staticmethod
    def query_value(parameters, key, default=None):
        values = parameters.get(key)
        if values is None:
            return default
        if len(values) != 1:
            raise StorageError(HTTPStatus.BAD_REQUEST, "Некорректные параметры запроса.")
        return values[0]

    def read_json(self, invalid_message, format_message=None, max_bytes=99999):
        format_message = format_message or invalid_message
        lengths = self.headers.get_all("Content-Length", [])
        if len(lengths) != 1 or not re.fullmatch(r"[0-9]{1,7}", lengths[0]) or int(lengths[0]) > max_bytes or "Transfer-Encoding" in self.headers:
            raise StorageError(HTTPStatus.BAD_REQUEST, format_message)
        if self.headers.get_content_type() != "application/json":
            raise StorageError(HTTPStatus.UNSUPPORTED_MEDIA_TYPE, format_message)
        try:
            payload = json.loads(self.rfile.read(int(lengths[0])).decode("utf-8"))
        except (ValueError, RecursionError):
            raise StorageError(HTTPStatus.BAD_REQUEST, invalid_message) from None
        if not isinstance(payload, dict):
            raise StorageError(HTTPStatus.BAD_REQUEST, invalid_message)
        return payload

    def fail(self, status, message):
        self.send_json(status, {"error": message}, send_body=self.command != "HEAD")

    def send_json(self, status, payload, send_body=True, set_cookie=None):
        body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        self.send_headers(status, "application/json; charset=utf-8", len(body))
        if set_cookie is not None:
            self.send_header("Set-Cookie", set_cookie)
        self.end_headers()
        if send_body:
            self.wfile.write(body)

    def send_file(self, path, content_type, send_body):
        with path.open("rb") as source:
            self.send_stream(source, content_type, send_body)

    def send_stream(self, source, content_type, send_body, download_name=None, preview=False):
        self.send_headers(HTTPStatus.OK, content_type, os.fstat(source.fileno()).st_size, preview)
        if download_name is not None:
            self.send_header("Content-Disposition", f"attachment; filename*=UTF-8''{quote(download_name, safe='')}")
        self.end_headers()
        if send_body:
            try:
                shutil.copyfileobj(source, self.wfile, BUFFER_SIZE)
            except OSError:
                self.close_connection = True

    def send_headers(self, status, content_type, size, preview=False):
        self.send_response(status)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(size))
        self.send_header("Cache-Control", "no-store")
        self.send_header("X-Content-Type-Options", "nosniff")
        if preview:
            sandbox = "; sandbox" if content_type == "image/svg+xml" else ""
            policy = f"default-src 'none'; frame-ancestors 'self'{sandbox}"
        else:
            policy = "default-src 'self'; script-src 'self' 'wasm-unsafe-eval'; font-src 'self' blob:; object-src 'none'; base-uri 'none'; frame-ancestors 'none'"
        self.send_header("Content-Security-Policy", policy)


def read_config(path):
    config = ConfigParser(interpolation=None)
    try:
        with path.open(encoding="utf-8-sig") as source:
            config.read_file(source)
    except (ConfigError, UnicodeError):
        raise ValueError(f"Check the syntax and encoding of {path}.") from None
    return config


def apply_new_deletion_password(path):
    try:
        original = path.read_bytes()
    except FileNotFoundError:
        return
    config = ConfigParser(interpolation=None)
    try:
        text = original.decode("utf-8-sig")
        config.read_string(text)
    except (ConfigError, UnicodeError):
        raise ValueError(f"Check the syntax and encoding of {path}.") from None
    password = config.get("delete", "new_password", fallback="")
    if not password:
        return
    if len(password) > 256 or any(character in password for character in "\r\n\x00"):
        raise ValueError("Set [delete] new_password to one line of at most 256 characters.")
    section = re.search(r"(?ms)^[ \t]*\[delete\][^\r\n]*\r?\n.*?(?=^[ \t]*\[|\Z)", text)
    if section is None:
        raise ValueError("Check [delete] in config.ini.")
    content = section.group()
    content, cleared = re.subn(r"(?mi)^[ \t]*new_password[ \t]*[:=][^\r\n]*", "new_password =", content, count=1)
    if not cleared:
        raise ValueError("Set new_password directly in [delete] in config.ini.")
    salt = token_bytes(16)
    hashed = pbkdf2_hmac("sha256", password.encode("utf-8"), salt, DELETE_HASH_ITERATIONS)
    setting = f"password_hash = pbkdf2_sha256${DELETE_HASH_ITERATIONS}${salt.hex()}${hashed.hex()}"
    content, replaced = re.subn(r"(?mi)^[ \t]*password_hash[ \t]*[:=][^\r\n]*", setting, content, count=1)
    if not replaced:
        newline = "\r\n" if "\r\n" in text else "\n"
        content = content.rstrip("\r\n") + newline + setting + newline
    updated = text[:section.start()] + content + text[section.end():]
    encoding = "utf-8-sig" if original.startswith(b"\xef\xbb\xbf") else "utf-8"
    temporary_path = None
    try:
        with tempfile.NamedTemporaryFile(dir=path.parent, prefix=".filedock-config-", delete=False) as temporary:
            temporary_path = Path(temporary.name)
            temporary.write(updated.encode(encoding))
        if path.read_bytes() != original:
            raise ValueError("config.ini changed while applying the deletion password. Restart FileDock again.")
        temporary_path.replace(path)
    finally:
        if temporary_path is not None:
            temporary_path.unlink(missing_ok=True)


def verify_deletion_password(password):
    if not isinstance(password, str) or not password or len(password) > 256:
        raise StorageError(HTTPStatus.FORBIDDEN, "Введите пароль удаления.")
    try:
        config = read_config(CONFIG_PATH)
        stored = config.get("delete", "password_hash")
        match = re.fullmatch(r"pbkdf2_sha256\$600000\$([a-f0-9]{32})\$([a-f0-9]{64})", stored)
        if match is None:
            raise ValueError
        salt, expected = (bytes.fromhex(value) for value in match.groups())
    except (OSError, ConfigError, ValueError):
        raise StorageError(HTTPStatus.SERVICE_UNAVAILABLE, "Пароль удаления не настроен.") from None
    try:
        entered = password.encode("utf-8")
    except UnicodeError:
        raise StorageError(HTTPStatus.FORBIDDEN, "Неверный пароль удаления.") from None
    computed = pbkdf2_hmac("sha256", entered, salt, DELETE_HASH_ITERATIONS)
    if not compare_digest(computed, expected):
        raise StorageError(HTTPStatus.FORBIDDEN, "Неверный пароль удаления.")


def configured_port(path):
    try:
        config = read_config(path)
    except FileNotFoundError:
        return DEFAULT_PORT
    try:
        port = config.getint("server", "port", fallback=DEFAULT_PORT)
    except ValueError:
        port = None
    if port is None or not 1 <= port <= 65535:
        raise ValueError(f"Set [server] port to a number from 1 to 65535 in {path}.")
    return port


def read_credentials(path):
    config = read_config(path)
    try:
        username = config.get("auth", "username").strip()
        password = config.get("auth", "password").strip()
    except ConfigError:
        raise ValueError(f"Check the [auth] section, username, and password in {path}.") from None
    if not username or not password:
        raise ValueError(f"Set a non-empty username and password in {path}.")
    if ":" in username or re.search(r"[\x00-\x1f\x7f]", username + password):
        raise ValueError(f"Use a username without colons and credentials without control characters in {path}.")
    return username, password


class StopRequested(Exception):
    """Stop marker was written by a local launcher or the CLI."""


def lan_address(requested):
    if requested:
        address = IPv4Address(requested)
        if any(address in network for network in LAN_NETWORKS):
            return str(address)
        raise ValueError("--lan needs a private IPv4 address from your local network.")
    if os.name != "nt":
        try:
            with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as route_socket:
                # Ask the routing table for the source address without sending a packet.
                route_socket.connect(("192.0.2.1", 9))
                return lan_address(route_socket.getsockname()[0])
        except (OSError, ValueError):
            raise ValueError("Specify your local IPv4 address with --lan IP.") from None
    query = (
        "Get-NetIPConfiguration | Where-Object { "
        "$_.NetAdapter.HardwareInterface -and $_.IPv4DefaultGateway -and $_.IPv4Address "
        "} | ForEach-Object { $_.IPv4Address.IPAddress }"
    )
    result = subprocess.run(
        ["powershell.exe", "-NoProfile", "-NonInteractive", "-Command", query],
        check=True, capture_output=True, text=True, timeout=15,
        creationflags=subprocess.CREATE_NO_WINDOW,
    )
    for candidate in result.stdout.splitlines():
        if not candidate.strip():
            continue
        try:
            return lan_address(candidate.strip())
        except ValueError:
            continue
    raise ValueError("No local IPv4 address found. Specify the address with --lan IP.")


def bind_server(host, port, storage, auth_config):
    for attempt in range(11):
        try:
            return FileDockServer((host, port), storage, auth_config)
        except OSError as error:
            if error.errno != errno.EADDRINUSE and getattr(error, "winerror", None) not in {10013, 10048}:
                raise
            if attempt == 10:
                raise OSError(f"Port {port} is occupied. Close the program using it or choose another port in config.ini.") from None
            sleep(0.2)


def run_server(args, control):
    with control.claim() as acquired:
        if not acquired:
            info = control.current()
            if info is None:
                print("FileDock is starting or stopping.")
            else:
                print(f"FileDock is already running at {info[0]}")
                if args.open:
                    webbrowser.open(info[0])
            return

        control.clear()
        port = args.port if args.port is not None else configured_port(CONFIG_PATH)
        host = "127.0.0.1" if args.lan is None else lan_address(args.lan)
        auth_config = None if args.lan is None else CONFIG_PATH
        if auth_config is not None:
            read_credentials(auth_config)
        storage = args.directory.expanduser().resolve()
        storage.mkdir(parents=True, exist_ok=True)
        server = bind_server(host, port, storage, auth_config)
        try:
            with server:
                apply_new_deletion_password(CONFIG_PATH)
                server.stop_marker = control.publish(host, server.server_port)
                url = f"http://{host}:{server.server_port}/"
                print(f"FileDock  {url}\nFiles     {storage}", flush=True)
                print(f"Config    {CONFIG_PATH}", flush=True)
                stop_launcher = "stop.cmd" if os.name == "nt" else "stop.sh"
                print(f"Press Ctrl+C or run {stop_launcher} to stop.", flush=True)
                try:
                    if args.open:
                        webbrowser.open(url)
                    server.serve_forever(poll_interval=0.2)
                except (KeyboardInterrupt, StopRequested):
                    pass
                finally:
                    server.close_connections()
            print("FileDock stopped.", flush=True)
        finally:
            control.clear()


def main():
    parser = argparse.ArgumentParser(description="FileDock local file storage")
    parser.add_argument("--port", type=int, help="override [server] port in config.ini (0 selects a free port)")
    parser.add_argument("--directory", type=Path, default=PROJECT / "files")
    parser.add_argument("--open", action="store_true", help="open FileDock in the default browser")
    parser.add_argument("--lan", nargs="?", const="", metavar="IP", help="serve on the local network, with a password")
    parser.add_argument("--stop", action="store_true", help="stop FileDock and close all its connections")
    args = parser.parse_args()
    if args.port is not None and not 0 <= args.port <= 65535:
        parser.error("--port must be between 0 and 65535")

    try:
        control = ServerControl()
        if args.stop:
            control.stop()
            print("FileDock stopped.", flush=True)
        else:
            run_server(args, control)
    except (OSError, ValueError, subprocess.SubprocessError) as error:
        parser.exit(1, f"FileDock: {error}\n")


if __name__ == "__main__":
    main()
