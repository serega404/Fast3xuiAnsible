"""Проверяет SSH и DNS с управляющей машины перед развёртыванием.

В режиме HOST DOMAIN определяет порт SSH, разрешает домен и выводит JSON.
В режиме --compare JSON читает адреса VPS из stdin и сравнивает их с DNS.
Второй режим возвращает 0 при совпадении и 2, если домен не подтверждён.
"""

import ipaddress
import json
import socket
import sys


def public(lines):
    """Возвращает уникальные публичные IPv4 и IPv6 из строк с адресами VPS."""
    result = set()
    for line in lines:
        try:
            ip = ipaddress.ip_interface(line.strip()).ip
        except ValueError:
            continue
        if ip.is_global and not ip.is_multicast:
            result.add(str(ip))
    return result


if sys.argv[1] == "--compare":
    data = json.loads(sys.argv[2])
    ips = public(sys.stdin)
    dns = set(data["dns"])
    # Домен подтверждён, если найден хотя бы один DNS-адрес и все они принадлежат VPS.
    ok = bool(dns) and dns <= ips
    print(data["domain"], "DNS:", sorted(dns), "VPS:", sorted(ips),
          "OK" if ok else "не подтверждено")
    sys.exit(0 if ok else 2)

host, domain = sys.argv[1:]
# Сначала проверяем порт после развёртывания, затем стандартный порт нового VPS.
for port in (2202, 22):
    try:
        with socket.create_connection((host, port), timeout=4) as conn:
            # Баннер подтверждает, что открытый TCP-порт отвечает по SSH.
            if conn.recv(255).startswith(b"SSH-"):
                break
    except OSError:
        pass
else:
    sys.exit("SSH недоступен на 2202 и 22")
try:
    records = sorted({row[4][0] for row in socket.getaddrinfo(domain, 443)})
except socket.gaierror:
    # Пустой список позволит Ansible запросить решение после сравнения адресов.
    records = []
print(json.dumps(dict(port=port, domain=domain, dns=records)))
