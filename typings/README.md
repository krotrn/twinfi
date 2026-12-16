# Type stubs

Type information for the optional libraries twinfi uses that ship none:
`jeepney` (Wi-Fi Direct over D-Bus) and `qrcode` (the share QR code). They
describe only what twinfi calls, so the type checker sees every use; mypy reads
them through `mypy_path` in pyproject.toml. Nothing here is installed.
