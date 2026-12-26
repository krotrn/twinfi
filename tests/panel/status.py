"""Prints what the stand-in command answers to ``status --json``, with the hotspot on and off."""

import json

from tests.documents import client, hotspot, status

if __name__ == "__main__":
    clients = [client(f"02:00:00:00:00:0{number}") for number in range(3)]
    print(json.dumps({"on": status(hotspot=hotspot(ssid="Home-Hotspot"), clients=clients), "off": status()}))
