# Attribution

Moect MCP is an independent Windows integration, distributed under GPL-3.0-only.
It is not affiliated with Tencent or an official distribution of Moect.

- Portions of `mcp_server.py`, `core/` and `wx4/` derive from [Moect 1.4.1](https://github.com/mofan6/Moect/tree/976967020cc2505755bd39e6ad8021bbd19e9ec9) by mofan6 and contributors, GPL-3.0. Modified 2026-12-17 for revision checks, unified MCP tools, selective database opening and text-only analysis. Media export, the desktop app, account connection code and image assets are not included.
- The Moect reader derives from [WeChatMsg](https://github.com/LC044/WeChatMsg) (SiYuan and contributors, revision 2622c32b38d595c7b29356f2ed95a1870c9796f4, GPL-3.0) and [WeChatMsg-4x](https://github.com/chenanhan230-del/WeChatMsg-4x) (ea4d3f2). See [upstream notices](https://github.com/mofan6/Moect/blob/976967020cc2505755bd39e6ad8021bbd19e9ec9/THIRD_PARTY_LICENSES/Moect-NOTICES.txt).
- Python dependencies and uv are downloaded separately at installation. See `pyproject.toml` and `uv.lock`. No user database, webhook configuration or Python runtime is distributed.

Version 2 adds a derived SQLite full-text index, local models, customer notes, and local media readers. Model files are downloaded separately and SHA-256 checked. They are not part of this source release.

- [BAAI/bge-small-zh-v1.5](https://huggingface.co/BAAI/bge-small-zh-v1.5), [quantized ONNX export by Xenova](https://huggingface.co/Xenova/bge-small-zh-v1.5/tree/75c43b069aac4d136ba6bc1122f995fedcfd2781).
- [Chinese Zipformer CTC model for sherpa-onnx](https://huggingface.co/csukuangfj/sherpa-onnx-streaming-zipformer-small-ctc-zh-int8-2025-04-01/tree/763e4e5169ede1a08c65ee03b20ee6adb797ad0a).
- Windows OCR uses the installed Windows language components. Voice decoding uses pysilk-mod and opuslib-next-bundled.
