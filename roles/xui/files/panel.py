"""Вспомогательный скрипт Ansible для настройки 3x-ui на VPS.

- init создаёт учётные данные при чистой установке, привязывает панель
  к 0.0.0.0, сервер подписок к 127.0.0.1 и задаёт публичный HTTPS-адрес подписок.
- validate проверяет целостность SQLite, наличие администратора и таблицы
  входящих подключений, а также допустимость пути подписки и портов.
- check-cert-files проверяет файлы TLS панели и активных подключений перед импортом.
- info возвращает JSON с портом панели и настройками подписок для Ansible и Caddy.
- provision через локальный API создаёт входящее подключение VLESS Reality
  и первого клиента при чистой установке. Возвращает реквизиты панели,
  ссылку vless:// и URL подписки для сохранения на управляющей машине.

Файл .bootstrap.json хранит данные между init и provision, чтобы Ansible
мог продолжить прерванную настройку с теми же реквизитами.
"""
import http.cookiejar
import json
import os
from pathlib import Path
import re
import secrets
import sqlite3
import subprocess
import sys
import urllib.request
import uuid

ROOT = Path(os.getenv("XUI_DB_FOLDER", "/etc/x-ui"))
DB = ROOT / "x-ui.db"
PENDING = ROOT / ".bootstrap.json"


def read(path):
    """Читает настройки 3x-ui из базы SQLite, открытой только для чтения."""
    with sqlite3.connect(path.as_uri() + "?mode=ro", uri=True) as db:
        return dict(db.execute("SELECT key,value FROM settings"))


def validate(path):
    """Проверяет целостность базы, наличие администратора и настройки подписок."""
    with sqlite3.connect(path.as_uri() + "?mode=ro", uri=True) as db:
        if db.execute("PRAGMA integrity_check").fetchall() != [("ok",)]:
            raise ValueError("Повреждённая SQLite")
        if not db.execute("SELECT id FROM users LIMIT 1").fetchone():
            raise ValueError("Нет администратора")
        # При импорте таблица должна существовать, даже если подключений ещё нет.
        db.execute("SELECT id FROM inbounds LIMIT 1")
    info(read(path))


def check_cert_files(path, release_dir):
    """Возвращает список недоступных файлов TLS, указанных в импортируемой базе."""
    settings = read(path)
    references = [(label, settings.get(key)) for label, key in
                  [("Панель", "webCertFile"), ("Панель", "webKeyFile")]]
    with sqlite3.connect(path.as_uri() + "?mode=ro", uri=True) as db:
        rows = db.execute("SELECT id, port, stream_settings FROM inbounds WHERE enable = 1")
        for inbound_id, port, stream in rows:
            config = json.loads(stream or "{}")
            tls = config.get("tlsSettings") or {}
            for certificate in tls.get("certificates") or []:
                for key in ("certificateFile", "keyFile"):
                    references.append((f"Входящее подключение {inbound_id}, порт {port}", certificate.get(key)))

    missing = []
    for label, name in references:
        if not name:
            continue
        cert_path = release_dir / name
        if not cert_path.is_file() or not os.access(cert_path, os.R_OK):
            missing.append(f"{label}: {str(cert_path)!r}")
    return list(dict.fromkeys(missing))


def info(s):
    """Возвращает параметры подписок и порт панели после проверки пути и портов."""
    # Приводим путь к виду /префикс/ и отсеиваем символы, опасные в шаблоне Caddy.
    path = "/" + s.get("subPath", "/sub/").strip("/") + "/"
    if not re.fullmatch(r"/(?:[A-Za-z0-9_~-]+/)+", path):
        raise ValueError("Недопустимый путь подписки")
    sub = int(s.get("subPort", 2096))
    panel = int(s.get("webPort", 2053))
    # Эти порты уже выделены под HTTP, Xray, локальный TLS Caddy и SSH.
    if len({panel, sub, 80, 443, 8443, 2202}) != 6 or not (0 < panel <= 65535 and 0 < sub <= 65535):
        raise ValueError("Конфликт портов")
    return dict(path=path, port=sub, panel=panel, enabled=s.get("subEnable", "true") == "true")


def initialize(domain):
    """Настраивает прослушивание панели на всех IPv4-интерфейсах и публичный HTTPS-адрес подписок."""
    # Сохраняем исходные реквизиты до вызова x-ui, чтобы использовать их при повторном запуске.
    if not DB.exists() and not PENDING.exists():
        pending = dict(username=secrets.token_hex(8), password=secrets.token_urlsafe(27),
                       path="/" + secrets.token_hex(16) + "/", port=2053,
                       uuid=str(uuid.uuid4()), sid=secrets.token_hex(8), sub=secrets.token_hex(16))
        PENDING.write_text(json.dumps(pending))
    args = ["./x-ui", "setting", "-listenIP", "0.0.0.0"]
    if PENDING.exists():
        data = json.loads(PENDING.read_text())
        args += ["-username", data["username"], "-password", data["password"],
                 "-webBasePath", data["path"], "-port", str(data["port"])]
    subprocess.run(args, check=True, stdout=subprocess.DEVNULL)
    validate(DB)
    s = read(DB)
    cfg = info(s)
    # Публичный HTTPS обслуживает Caddy. Сервер подписок принимает HTTP только на localhost.
    changes = {"webListen": "0.0.0.0", "subListen": "127.0.0.1",
               "subPath": cfg["path"], "subURI": "https://" + domain + cfg["path"],
               "subDomain": domain, "subCertFile": "", "subKeyFile": ""}
    with sqlite3.connect(DB) as db:
        for key, value in changes.items():
            if key in s:
                db.execute("UPDATE settings SET value=? WHERE key=?", (value, key))
            else:
                db.execute("INSERT INTO settings(key,value) VALUES(?,?)", (key, value))


def provision(domain, arch):
    """Создаёт первое подключение при чистой установке и выводит реквизиты и ссылки."""
    data = json.loads(PENDING.read_text())
    url = f"http://127.0.0.1:{data['port']}{data['path']}"
    # Игнорируем системный прокси для localhost и сохраняем сессионные cookies панели.
    session = urllib.request.build_opener(urllib.request.ProxyHandler({}),
        urllib.request.HTTPCookieProcessor(http.cookiejar.CookieJar()))

    def api(route, body=None):
        """Выполняет GET или POST к API панели и возвращает поле obj успешного ответа."""
        headers = {"X-Requested-With": "XMLHttpRequest", "Content-Type": "application/json"}
        payload = None
        if body is not None:
            # Панель требует CSRF-токен для POST-запросов, включая вход.
            headers["X-CSRF-Token"] = api("csrf-token")
            payload = json.dumps(body).encode()
        req = urllib.request.Request(url + route, payload, headers)
        with session.open(req, timeout=15) as result:
            obj = json.load(result)
        if not obj.get("success"):
            raise RuntimeError(route + ": " + str(obj.get("msg")))
        return obj.get("obj")

    api("login", {k: data[k] for k in ("username", "password")})
    prefix = "panel/api/inbounds/"
    existing = api(prefix + "list") or []
    # Создаём подключение только в пустой панели. При повторном запуске ищем уже созданное.
    if not existing:
        keys = subprocess.check_output(["bin/xray-linux-" + arch, "x25519"], text=True)
        private, public = [line.split(": ", 1)[1] for line in keys.splitlines()[:2]]
        client = dict(id=data["uuid"], email="default", enable=True, flow="xtls-rprx-vision",
                      subId=data["sub"], limitIp=0, totalGB=0, expiryTime=0)
        # Обычный HTTPS-трафик на 443 Xray передаёт локальному Caddy на 8443.
        reality = dict(show=False, target="127.0.0.1:8443", serverNames=[domain],
                       privateKey=private, shortIds=[data["sid"]], xver=0,
                       settings=dict(publicKey=public, fingerprint="chrome", serverName=domain, spiderX="/"))
        api(prefix + "add", dict(remark="VLESS Reality", enable=True, port=443,
            listen="", protocol="vless", settings=dict(clients=[client], decryption="none"),
            streamSettings=dict(network="tcp", security="reality", realitySettings=reality),
            sniffing=dict(enabled=False)))
        existing = api(prefix + "list")
    inbound = next(i for i in existing if i["port"] == 443)
    # Проверяем UUID, прежде чем выдать ссылку для найденного подключения.
    if not any(c["id"] == data["uuid"] for c in inbound["settings"]["clients"]):
        raise ValueError("Конфликт конфигурации клиента")
    public = inbound["streamSettings"]["realitySettings"]["settings"]["publicKey"]
    client = (f"vless://{data['uuid']}@{domain}:443?encryption=none&security=reality"
              f"&type=tcp&flow=xtls-rprx-vision&fp=chrome&sni={domain}&pbk={public}&sid={data['sid']}#{domain}")
    print(json.dumps(dict(panel={k: data[k] for k in ("username", "password", "path", "port")},
                          client=client, subscription=read(DB)["subURI"] + data["sub"])))


if __name__ == "__main__":
    os.umask(0o077)
    action = sys.argv[1]
    if action == "init":
        initialize(sys.argv[2])
    elif action == "validate":
        validate(Path(sys.argv[2]))
    elif action == "check-cert-files":
        missing = check_cert_files(Path(sys.argv[2]), Path(sys.argv[3]))
        if missing:
            sys.exit("Файлы TLS недоступны на VPS. Подготовьте сертификаты и ключи перед импортом.\n"
                     + "\n".join(missing))
    elif action == "info":
        # При первой установке Caddy нужны параметры подписок ещё до замены базы.
        source = Path(sys.argv[2]) if len(sys.argv) > 2 else DB
        print(json.dumps(info(read(source))))
    elif action == "provision":
        provision(*sys.argv[2:])
