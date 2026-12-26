import http.server
import json
import os
import sys
import tempfile
import threading
import unittest
import xml.etree.ElementTree as ET

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))
import template_bridge as bridge  # noqa: E402

XML = """<?xml version="1.0"?>
<Container version="2">
  <Name>My App</Name>
  <Repository>example/app:1.2</Repository>
  <Network>br0</Network>
  <MyIP>192.0.2.5</MyIP>
  <MyMAC>02:42:ac:11:00:02</MyMAC>
  <Shell>bash</Shell>
  <Privileged>false</Privileged>
  <Overview>Line one&lt;br/&gt;Line &lt;b&gt;two&lt;/b&gt;</Overview>
  <Category>Tools:Utilities Network:DNS</Category>
  <WebUI>http://[IP]:[PORT:80]/</WebUI>
  <TemplateURL>https://example.com/app.xml</TemplateURL>
  <ExtraParams>--runtime=nvidia</ExtraParams>
  <PostArgs>serve --all</PostArgs>
  <CPUset>0,2</CPUset>
  <Config Name="Data" Target="/config" Default="" Mode="rw,slave" Description="d" Type="Path" Display="advanced" Required="true" Mask="false">/mnt/user/appdata/app</Config>
  <Config Name="Unused" Target="/x" Default="" Mode="ro" Description="" Type="Path" Display="always" Required="false" Mask="false"/>
  <Config Name="Web" Target="80" Default="8080" Mode="tcp" Description="" Type="Port" Display="always" Required="true" Mask="false">8081</Config>
  <Config Name="DNS" Target="53" Default="53" Mode="udp" Description="" Type="Port" Display="always" Required="true" Mask="false"/>
  <Config Name="Secret" Target="PASS" Default="" Mode="" Description="" Type="Variable" Display="always" Required="true" Mask="true">a&amp;amp;b&amp;lt;c&amp;copy=1</Config>
  <Config Name="Flag" Target="FLAG" Default="on|off" Mode="" Description="" Type="Variable" Display="always" Required="false" Mask="false"/>
  <Config Name="Label" Target="my.label" Default="" Mode="" Description="" Type="Label" Display="always" Required="false" Mask="false">yes</Config>
  <Config Name="GPU" Target="" Default="" Mode="" Description="" Type="Device" Display="always" Required="false" Mask="false">/dev/dri</Config>
  <Config Name="Stick" Target="" Default="" Mode="" Description="" Type="Device" Display="always" Required="false" Mask="false">/dev/ttyUSB0:/dev/ttyACM0</Config>
</Container>
"""
MAP = {"machines": {
    "u": {"paths": {"appdata": "/mnt/user/appdata", "user": "/mnt/user"},
          "networks": {"lan": "br0"}, "devices": {"zigbee": "/dev/ttyUSB0"}},
    "m": {"paths": {"appdata": "/mnt/pool/appdata", "user": "/mnt/share"},
          "networks": {"lan": "lan"}, "devices": {"zigbee": "/dev/ttyACM3"}}}}


class ToMos(unittest.TestCase):
    def setUp(self):
        self.out, self.warnings = bridge.unraid_to_mos(XML)

    def test_fields(self):
        out = self.out
        self.assertEqual(out["name"], "MyApp")
        self.assertEqual(out["custom_ip"], "192.0.2.5")
        self.assertEqual(out["cpu_set"], "0,2")
        self.assertEqual(out["post_parameters"], "serve --all")
        self.assertEqual(out["description"], "Line one\nLine two")
        self.assertEqual(out["category"], ["Tools", "Utilities", "Network", "DNS"])
        self.assertEqual(out["extra_parameters"], "--runtime=nvidia --mac-address=02:42:ac:11:00:02")

    def test_values(self):
        variables = {item["key"]: item for item in self.out["variables"]}
        self.assertEqual(variables["PASS"]["value"], "a&b<c&copy=1")
        self.assertEqual(variables["FLAG"]["value"], "on")
        self.assertEqual(variables["FLAG"]["default"], "on|off")
        self.assertEqual([(p["host"], p["container"], p["protocol"]) for p in self.out["ports"]],
                         [("8081", "80", "tcp"), ("53", "53", "udp")])
        self.assertEqual([(d["host"], d["container"]) for d in self.out["devices"]],
                         [("/dev/dri", "/dev/dri"), ("/dev/ttyUSB0", "/dev/ttyACM0")])

    def test_optional_empty_path_is_reported_and_dropped(self):
        self.assertEqual([p["name"] for p in self.out["paths"]], ["Data"])
        self.assertTrue(any("Unused" in w for w in self.warnings))

    def test_scrub_removes_masked_values(self):
        out, _ = bridge.unraid_to_mos(XML, scrub=True)
        self.assertNotIn("a&b", json.dumps(out))

    def test_portmap_and_v1(self):
        portmap = ("<Container version='2'><Name>a</Name><Repository>r</Repository><PortMap><Port>"
                   "<HostPort>90</HostPort><ContainerPort>80</ContainerPort><Protocol>tcp</Protocol>"
                   "</Port></PortMap></Container>")
        v1 = ("<Container><Name>a</Name><Repository>r</Repository><Networking><Mode>host</Mode>"
              "<Publish><Port><HostPort>90</HostPort><ContainerPort>80</ContainerPort></Port></Publish>"
              "</Networking><Data><Volume><HostDir>/h</HostDir><ContainerDir>/c</ContainerDir>"
              "<Mode>ro</Mode></Volume></Data></Container>")
        self.assertEqual(bridge.unraid_to_mos(portmap)[0]["ports"][0]["host"], "90")
        out = bridge.unraid_to_mos(v1)[0]
        self.assertEqual((out["network"], out["ports"][0]["container"], out["paths"][0]["mode"]),
                         ("host", "80", "ro"))

    def test_invalid_input(self):
        for text in ("<Container", "<Other/>", "<Container version='2'><Name>a</Name></Container>"):
            with self.assertRaises(bridge.BridgeError):
                bridge.unraid_to_mos(text)


class RoundTrip(unittest.TestCase):
    def test_mos_unraid_mos_is_lossless(self):
        first, _ = bridge.unraid_to_mos(XML)
        second, _ = bridge.unraid_to_mos(bridge.mos_to_unraid(first)[0])
        first["category"] = second["category"] = None
        self.assertEqual(first, second)

    def test_mapping_there_and_back(self):
        there, _ = bridge.unraid_to_mos(XML, bridge.Mapping(MAP, "u", "m"))
        self.assertEqual(there["paths"][0]["host"], "/mnt/pool/appdata/app")
        self.assertEqual(there["network"], "lan")
        self.assertEqual(there["devices"][1]["host"], "/dev/ttyACM3")
        self.assertEqual(there["devices"][1]["container"], "/dev/ttyACM0")
        back, _ = bridge.mos_to_unraid(there, bridge.Mapping(MAP, "m", "u"))
        self.assertEqual(bridge.unraid_to_mos(back)[0]["paths"], bridge.unraid_to_mos(XML)[0]["paths"])

    def test_base_keeps_fields_the_other_side_lacks(self):
        mos, _ = bridge.unraid_to_mos(XML, base={"name": "old", "gpus": ["x"], "no_autoupdate": True})
        self.assertEqual((mos["name"], mos["gpus"], mos["no_autoupdate"]), ("MyApp", ["x"], True))
        for item in mos["paths"]:
            item.pop("description")
        root = ET.fromstring(bridge.mos_to_unraid(mos, base=XML)[0])
        self.assertEqual(root.findtext("TemplateURL"), "https://example.com/app.xml")
        self.assertEqual(root.findtext("Category"), "Tools:Utilities Network:DNS")
        self.assertEqual(root.find("Config[@Type='Path']").get("Description"), "d")
        self.assertEqual(len(root.findall("Name")), 1)


class DockerManLabels(unittest.TestCase):
    LABELS = [{"key": "net.unraid.docker.managed", "value": "composeman"},
              {"key": "net.unraid.docker.icon", "value": "https://example.com/i.png"},
              {"key": "my.label", "value": "yes"}]

    def test_reserved_labels_move_to_the_fields_dockerman_reads(self):
        xml, _ = bridge.mos_to_unraid({"name": "a", "repo": "r", "labels": self.LABELS})
        root = ET.fromstring(xml)
        self.assertEqual([c.get("Target") for c in root.findall("Config")], ["my.label"])
        self.assertEqual(root.findtext("Icon"), "https://example.com/i.png")

    def test_reserved_labels_do_not_reach_mos(self):
        configs = "".join(f"<Config Type='Label' Name='l' Target='{item['key']}'>{item['value']}</Config>"
                          for item in self.LABELS)
        out, _ = bridge.unraid_to_mos(
            f"<Container version='2'><Name>a</Name><Repository>r</Repository>{configs}</Container>")
        self.assertEqual([item["key"] for item in out["labels"]], ["my.label"])
        self.assertEqual(out["icon"], "https://example.com/i.png")


class Cli(unittest.TestCase):
    def test_existing_file_needs_force_and_leaves_backup(self):
        with tempfile.TemporaryDirectory() as folder:
            source = os.path.join(folder, "my-App.xml")
            with open(source, "w") as handle:
                handle.write(XML)
            command = ["to-mos", source, "-o", folder]
            self.assertEqual(bridge.main(command), 0)
            self.assertEqual(bridge.main(command), 1)
            self.assertEqual(bridge.main(command + ["--force"]), 0)
            self.assertTrue(os.path.exists(os.path.join(folder, "MyApp.json.bak")))


class Push(unittest.TestCase):
    def test_push_creates_once_unless_replace(self):
        created = []

        class Handler(http.server.BaseHTTPRequestHandler):
            def reply(self, body):
                self.send_response(200)
                self.end_headers()
                self.wfile.write(json.dumps(body).encode())

            def do_GET(self):
                self.reply({"installed": [c["name"] for c in created], "removed": []})

            def do_POST(self):
                assert self.headers["Authorization"] == "Bearer secret"
                created.append(json.loads(self.rfile.read(int(self.headers["Content-Length"]))))
                self.reply({"message": "ok"})

            def log_message(self, *args):
                pass

        server = http.server.HTTPServer(("127.0.0.1", 0), Handler)
        threading.Thread(target=server.serve_forever, daemon=True).start()
        self.addCleanup(server.server_close)
        self.addCleanup(server.shutdown)
        url = f"http://127.0.0.1:{server.server_port}"
        template, _ = bridge.unraid_to_mos(XML)
        bridge.push(template, url, "secret")
        with self.assertRaises(bridge.BridgeError):
            bridge.push(template, url, "secret")
        bridge.push(template, url, "secret", replace=True)
        self.assertEqual(len(created), 2)

    def test_push_refuses_empty_host(self):
        with self.assertRaises(bridge.BridgeError):
            bridge.push({"name": "a", "repo": "r", "paths": [{"name": "p", "host": "", "container": "/c"}]},
                        "http://127.0.0.1:1", "t")


if __name__ == "__main__":
    unittest.main()
