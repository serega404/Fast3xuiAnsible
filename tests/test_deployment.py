import importlib.util
import json
from pathlib import Path
import sqlite3
import subprocess
import sys
import tempfile
import unittest

import jinja2

ROOT = Path(__file__).resolve().parents[1]
spec = importlib.util.spec_from_file_location("panel", ROOT / "roles/xui/files/panel.py")
panel = importlib.util.module_from_spec(spec)
spec.loader.exec_module(panel)


class DeploymentTests(unittest.TestCase):
    def test_dns(self):
        for records, expected in [(["8.8.8.8"], 0), (["8.8.8.8", "2606:4700:4700::1111"], 0),
                                  ([], 2), (["1.1.1.1"], 2), (["8.8.8.8", "1.1.1.1"], 2)]:
            data = json.dumps(dict(domain="vpn.example.org", dns=records))
            result = subprocess.run([sys.executable, ROOT / "roles/preflight/files/check.py", "--compare", data],
                                    input="10.0.0.1/24\n8.8.8.8\n2606:4700:4700::1111/64\n",
                                    text=True, capture_output=True)
            self.assertEqual(result.returncode, expected, result.stderr)

    def test_import(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "x-ui.db"
            with sqlite3.connect(path) as db:
                db.executescript("""
                    CREATE TABLE settings(key TEXT, value TEXT);
                    INSERT INTO settings VALUES ('subPath', '/my-path'), ('subPort', '5000');
                    CREATE TABLE users(id INTEGER);
                    CREATE TABLE inbounds(id INTEGER);
                """)
                with self.assertRaises(ValueError):
                    panel.validate(path)
                db.execute("INSERT INTO users VALUES (1)")
            panel.validate(path)
            config = panel.info(panel.read(path))
            self.assertEqual((config["path"], config["port"]), ("/my-path/", 5000))
            path.write_bytes(b"bad")
            with self.assertRaises(sqlite3.DatabaseError):
                panel.validate(path)

    def test_import_requires_external_tls_files_for_enabled_inbounds(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            path = root / "x-ui.db"
            stream = json.dumps({"tlsSettings": {"certificates": [
                {"certificateFile": "server.crt", "keyFile": "server.key"}
            ]}})
            with sqlite3.connect(path) as db:
                db.execute("CREATE TABLE settings(key TEXT, value TEXT)")
                db.execute("CREATE TABLE inbounds(id INTEGER, port INTEGER, enable INTEGER, stream_settings TEXT)")
                db.execute("INSERT INTO inbounds VALUES (1, 443, 1, ?)", (stream,))
                db.execute("INSERT INTO inbounds VALUES (2, 8443, 0, ?)", (stream,))
            missing = panel.check_cert_files(path, root)
            self.assertEqual(len(missing), 2)
            self.assertTrue(all("порт 443" in entry for entry in missing))
            for name in ("server.crt", "server.key"):
                (root / name).touch()
            self.assertEqual(panel.check_cert_files(path, root), [])

    def test_invalid_proxy(self):
        for settings in [{"subPath": "/"}, {"subPath": "/path/*"}, {"subPort": "2053"},
                         {"subPort": "8443"}, {"subPort": "0"}, {"subPath": "/a/../b/"}]:
            with self.assertRaises(ValueError):
                panel.info(settings)

    def test_caddy(self):
        template = jinja2.Template((ROOT / "examples/Caddyfile.j2").read_text(), undefined=jinja2.StrictUndefined)
        for enabled in (True, False):
            conf = template.render(reality_target="vpn.example.org", xui_sub_enabled=enabled,
                                   xui_sub_port=5000, xui_sub_path="/my-path/")
            self.assertIn("redir https://vpn.example.org{uri} 308", conf)
            self.assertEqual("handle /my-path/*" in conf, enabled)
            self.assertEqual("reverse_proxy 127.0.0.1:5000" in conf, enabled)
            self.assertNotIn("2053", conf)

    def test_ssh(self):
        template = jinja2.Template((ROOT / "roles/ssh/templates/switch.sh.j2").read_text())
        for alpine in (True, False):
            script = template.render(alpine=alpine, ansible_port=22)
            subprocess.run(["sh", "-n"], input=script, text=True, check=True)
            self.assertIn("AuthenticationMethods publickey", script)
            self.assertIn("PerSourcePenalties", script)
            self.assertLess(script.index("nohup"), script.index('> "$cfg"'))
