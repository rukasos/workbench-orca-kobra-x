"""Gera o pacote limpo do Anycubic Cloud Workbench para publicacao no Orca Cloud (Plugin Hub).

Remove completamente o auto-updater externo via GitHub (raw.githubusercontent.com e
sobrescrita de __file__), mantendo 100% das demais funcionalidades do plugin.
"""

import os
import re
import shutil

BASE_DIR = os.path.dirname(os.path.abspath(__file__))
SRC_PLUGIN = os.path.join(BASE_DIR, "anycubic_cloud_workbench.py")
RELEASE_DIR = os.path.join(BASE_DIR, "Orca_Cloud_Release")
DST_PLUGIN = os.path.join(RELEASE_DIR, "anycubic_cloud_workbench_any.py")
SRC_SHOTS = os.path.join(BASE_DIR, "docs", "images")
DST_SHOTS = os.path.join(RELEASE_DIR, "screenshots")


def build_hub_plugin() -> str:
    with open(SRC_PLUGIN, "r", encoding="utf-8") as fh:
        code = fh.read().replace("\r\n", "\n")

    m_ver = re.search(r'PLUGIN_VERSION\s*=\s*"([^"]+)"', code)
    version = m_ver.group(1) if m_ver else "1.4.2"

    # 1. Remove entire external GitHub auto-updater block
    code, n1 = re.subn(
        r"# Auto-updater:.*?^# Local OctoPrint-compatible bridge\.",
        (
            "# Updates are managed natively by OrcaSlicer Plugin Hub (Orca Cloud).\n"
            "def updater_status() -> dict:\n"
            "    return {\n"
            '        "current_version": PLUGIN_VERSION,\n'
            '        "latest_version": PLUGIN_VERSION,\n'
            '        "status": "up_to_date",\n'
            '        "message": "",\n'
            '        "notes": "",\n'
            '        "last_check_ts": 0.0,\n'
            '        "restart_required": False,\n'
            "    }\n\n"
            "# Local OctoPrint-compatible bridge."
        ),
        code,
        count=1,
        flags=re.DOTALL | re.MULTILINE,
    )
    assert n1 == 1, "Falha ao remover bloco do auto-updater"

    # 2. Remove raw.githubusercontent.com network permission
    code, n2 = re.subn(
        r'^\s*"https://raw\.githubusercontent\.com",\n',
        "",
        code,
        count=1,
        flags=re.MULTILINE,
    )
    assert n2 == 1, "Falha ao remover permissao raw.githubusercontent.com"

    # 3. Remove Update button from sidebar footer (keep clean version label)
    code, n3 = re.subn(
        r'<div class="row-between">\n\s*<span class="muted" id="pluginVersionLabel">[^<]*</span>\n\s*<button id="btnCheckUpdate"[^\n]*\n\s*</div>',
        (
            '<div class="row-between">\n'
            f'        <span class="muted" id="pluginVersionLabel">Workbench v{version}</span>\n'
            '        <span class="muted" style="font-size:11px;">Orca Cloud</span>\n'
            "      </div>"
        ),
        code,
        count=1,
    )
    assert n3 == 1, "Falha ao remover btnCheckUpdate do rodape"

    # 4. Remove updateBar banner HTML
    code, n4 = re.subn(
        r'\s*<div id="updateBar"[\s\S]*?id="btnDismissUpdate"[\s\S]*?</div>\n\s*</div>',
        "",
        code,
        count=1,
    )
    assert n4 == 1, "Falha ao remover updateBar do HTML"

    # 5. Remove JS button handlers for btnCheckUpdate / btnDismissUpdate
    code, n5 = re.subn(
        r'^\s*if \(\$\("btnCheckUpdate"\)\)[^\n]*\n\s*if \(\$\("btnDismissUpdate"\)\)[^\n]*\n[\s\S]*?\n\s*\};\n',
        "",
        code,
        count=1,
        flags=re.MULTILINE,
    )
    assert n5 == 1, "Falha ao remover handlers JS do updater"

    # 6. Remove auto-update calls in poll, wb_check_update, and on_load
    code, n6 = re.subn(
        r'^\s*if not getattr\(self, "_auto_update_started", False\):\n[\s\S]*?pass\n',
        "",
        code,
        count=1,
        flags=re.MULTILINE,
    )
    assert n6 == 1, "Falha ao remover trigger de auto-update no poll"

    code, n7 = re.subn(
        r'^\s*if kind == "wb_check_update":\n\s*check_for_updates_async[^\n]*\n\s*return\n',
        "",
        code,
        count=1,
        flags=re.MULTILINE,
    )
    assert n7 == 1, "Falha ao remover handler wb_check_update"

    code, n8 = re.subn(
        r'^\s*try:\n\s*check_for_updates_async\(manual=False, delay=4\.0, on_done=self\._post_status\)\n\s*except Exception:\n\s*pass\n',
        "",
        code,
        count=1,
        flags=re.MULTILINE,
    )
    assert n8 == 1, "Falha ao remover trigger de auto-update no on_load"

    # Safety audit: zero leftover external updater references
    forbidden = [
        "raw.githubusercontent.com",
        "UPDATE_MANIFEST_URL",
        "UPDATE_SCRIPT_URL",
        "_check_and_apply_update",
        "check_for_updates_async",
        "workbench-orca-kobra-x",
        ".update.tmp",
    ]
    for token in forbidden:
        assert token not in code, f"Referencia proibida encontrada na build Hub: {token}"

    os.makedirs(RELEASE_DIR, exist_ok=True)
    with open(DST_PLUGIN, "w", encoding="utf-8", newline="\n") as fh:
        fh.write(code)

    # Copy sanitized screenshots
    if os.path.isdir(SRC_SHOTS):
        os.makedirs(DST_SHOTS, exist_ok=True)
        for fn in os.listdir(SRC_SHOTS):
            if fn.lower().endswith(".png"):
                shutil.copy2(os.path.join(SRC_SHOTS, fn), os.path.join(DST_SHOTS, fn))

    print(f"HUB_BUILD_OK: v{version} -> {DST_PLUGIN} ({os.path.getsize(DST_PLUGIN)} bytes)")
    return version


if __name__ == "__main__":
    build_hub_plugin()
