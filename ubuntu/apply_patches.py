#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""RustDesk Ubuntu 构建工具链：源码定制补丁引擎。

把 rustdesk-custom.ps1 里的定制逻辑（自建服务器/公钥、固定密码、完全访问、
禁用更新提示）移植为 Ubuntu/Linux 可执行的幂等补丁器，并提供 --check
静态校验模式（不写文件），用于在编译前确认官方源码锚点是否仍然匹配。

补丁内容（与 PowerShell 版保持一致）：
  1. libs/hbb_common/src/config.rs
     - RENDEZVOUS_SERVERS / RS_PUB_KEY 换成自建服务器与公钥
     - DEFAULT_SETTINGS / DEFAULT_LOCAL_SETTINGS 注入服务器、访问策略、禁更新等默认值
     - get_preset_password_storage_and_salt() 内置固定永久密码
     - 可选：锁定永久密码（UI 不可修改）
  2. src/common.rs
     - API 服务器兜底地址
     - check_software_update() 直接返回
  3. src/updater.rs
     - check_update() 直接返回（禁用检查与自动更新）

用法示例：
  python3 ubuntu/apply_patches.py --root build/rustdesk-1.4.9 --check
  python3 ubuntu/apply_patches.py --root build/rustdesk-1.4.9 \\
      --id-server hbbs.example.com:21116 \\
      --relay-server hbbr.example.com:21117 \\
      --api-server http://hbbs.example.com:21114 \\
      --public-key "SERVER_PUBLIC_KEY_BASE64" \\
      --preset-password "MyPassword"
"""

import argparse
import sys
from pathlib import Path

# 官方 1.4.9 源码中的默认值，替换失败时用于提示
_EXPECTED_RENDEZVOUS = (
    'pub const RENDEZVOUS_SERVERS: &[&str] = &["rs-ny.rustdesk.com"];\n'
    'pub const RS_PUB_KEY: &str = "OeVuKk5nlHiXp+APNn0Y3pC1Iwpwn44JGqrQCsWqmBw=";'
)


class PatchError(Exception):
    """补丁锚点缺失或源码结构不符合预期。"""


def _read_text(path):
    # 统一为 LF，避免 Windows 换行差异导致锚点失配
    return path.read_bytes().decode("utf-8").replace("\r\n", "\n")


def _write_text(path, text):
    path.write_bytes(text.encode("utf-8"))


def _make_patch(name, old, new):
    return {"name": name, "old": old, "new": new}


def _esc(value):
    """转义为 Rust 字符串字面量内容，避免密码等含引号/反斜杠时编译失败。"""
    return str(value).replace("\\", "\\\\").replace('"', '\\"')


def _config_patches(cfg, text):
    """构建 config.rs 的补丁列表。按源码内容选择 1.4.9+ 或 1.4.2 的密码机制。"""
    patches = []

    patches.append(_make_patch(
        "hbb_common: 自建服务器与公钥",
        _EXPECTED_RENDEZVOUS,
        'pub const RENDEZVOUS_SERVERS: &[&str] = &["%s"];\n'
        'pub const RS_PUB_KEY: &str = "%s";' % (_esc(cfg.id_server), _esc(cfg.public_key)),
    ))

    hide_cm = "Y" if cfg.hide_cm else "N"
    enable_update = "Y" if cfg.enable_check_update else "N"
    show_scam = "Y" if cfg.show_scam_warning else "N"

    patches.append(_make_patch(
        "hbb_common: 默认配置（服务器/访问策略/禁更新）",
        "    pub static ref DEFAULT_SETTINGS: RwLock<HashMap<String, String>> = Default::default();\n"
        "    pub static ref OVERWRITE_SETTINGS: RwLock<HashMap<String, String>> = Default::default();\n"
        "    pub static ref DEFAULT_DISPLAY_SETTINGS: RwLock<HashMap<String, String>> = Default::default();\n"
        "    pub static ref OVERWRITE_DISPLAY_SETTINGS: RwLock<HashMap<String, String>> = Default::default();\n"
        "    pub static ref DEFAULT_LOCAL_SETTINGS: RwLock<HashMap<String, String>> = Default::default();",
        "    pub static ref DEFAULT_SETTINGS: RwLock<HashMap<String, String>> = RwLock::new(\n"
        "        HashMap::from([\n"
        "            // Custom build defaults for %s self-hosted deployment.\n"
        "            (\"custom-rendezvous-server\".to_owned(), \"%s\".to_owned()),\n"
        "            (\"relay-server\".to_owned(), \"%s\".to_owned()),\n"
        "            (\"api-server\".to_owned(), \"%s\".to_owned()),\n"
        "            (\"key\".to_owned(), RS_PUB_KEY.to_owned()),\n"
        "            // Access control and approval policy.\n"
        "            (\"access-mode\".to_owned(), \"%s\".to_owned()),\n"
        "            (\"approve-mode\".to_owned(), \"%s\".to_owned()),\n"
        "            (\"verification-method\".to_owned(), \"%s\".to_owned()),\n"
        "            (\"allow-hide-cm\".to_owned(), \"%s\".to_owned()),\n"
        "            // Software update check.\n"
        "            (\"enable-check-update\".to_owned(), \"%s\".to_owned()),\n"
        "        ]),\n"
        "    );\n"
        "    pub static ref OVERWRITE_SETTINGS: RwLock<HashMap<String, String>> = Default::default();\n"
        "    pub static ref DEFAULT_DISPLAY_SETTINGS: RwLock<HashMap<String, String>> = Default::default();\n"
        "    pub static ref OVERWRITE_DISPLAY_SETTINGS: RwLock<HashMap<String, String>> = Default::default();\n"
        "    pub static ref DEFAULT_LOCAL_SETTINGS: RwLock<HashMap<String, String>> = RwLock::new(\n"
        "        HashMap::from([\n"
        "            // Software update check.\n"
        "            (\"enable-check-update\".to_owned(), \"%s\".to_owned()),\n"
        "            // Mobile scam warning prompt.\n"
        "            (\"show-scam-warning\".to_owned(), \"%s\".to_owned()),\n"
        "        ]),\n"
        "    );" % (
            _esc(cfg.id_server),
            _esc(cfg.id_server),
            _esc(cfg.relay_server),
            _esc(cfg.api_server),
            _esc(cfg.access_mode),
            _esc(cfg.approve_mode),
            _esc(cfg.verification_method),
            hide_cm,
            enable_update,
            enable_update,
            show_scam,
        ),
    ))

    if "fn get_preset_password_storage_and_salt" in text:
        # === 1.4.9+：h1 哈希 + salt 的预设密码机制 ===
        patches.append(_make_patch(
            "hbb_common: 内置固定永久密码（1.4.9+ h1 哈希）",
            "    pub fn get_preset_password_storage_and_salt() -> (String, String) {\n"
            "        let hard_settings = HARD_SETTINGS.read().unwrap();\n"
            '        let storage = hard_settings.get("password").cloned().unwrap_or_default();\n'
            '        let salt = hard_settings.get("salt").cloned().unwrap_or_default();\n'
            "        (storage, salt)\n"
            "    }",
            "    pub fn get_preset_password_storage_and_salt() -> (String, String) {\n"
            "        {\n"
            "            let hard_settings = HARD_SETTINGS.read().unwrap();\n"
            '            if let Some(storage) = hard_settings.get("password") {\n'
            '                let salt = hard_settings.get("salt").cloned().unwrap_or_default();\n'
            "                return (storage.clone(), salt);\n"
            "            }\n"
            "        }\n"
            "        // Custom build: fixed preset permanent password.\n"
            "        const PRESET_PERMANENT_PASSWORD: &str = \"%s\";\n"
            "        const PRESET_PASSWORD_SALT: &str = \"%s-preset-password-salt\";\n"
            "        let h1 = permanent_password::compute_permanent_password_h1(\n"
            "            PRESET_PERMANENT_PASSWORD,\n"
            "            PRESET_PASSWORD_SALT,\n"
            "        );\n"
            "        let storage = permanent_password::encode_permanent_password_storage_from_h1(&h1);\n"
            "        (storage, PRESET_PASSWORD_SALT.to_owned())\n"
            "    }" % (_esc(cfg.preset_password), _esc(cfg.id_server)),
        ))
    else:
        # === 1.4.2：明文永久密码 ===
        patches.append(_make_patch(
            "hbb_common: 内置固定永久密码（1.4.2 明文）",
            "    pub fn get_permanent_password() -> String {\n"
            "        let mut password = CONFIG.read().unwrap().password.clone();\n"
            "        if password.is_empty() {\n"
            '            if let Some(v) = HARD_SETTINGS.read().unwrap().get("password") {\n'
            "                password = v.to_owned();\n"
            "            }\n"
            "        }\n"
            "        password\n"
            "    }",
            "    pub fn get_permanent_password() -> String {\n"
            "        let mut password = CONFIG.read().unwrap().password.clone();\n"
            "        if password.is_empty() {\n"
            '            if let Some(v) = HARD_SETTINGS.read().unwrap().get("password") {\n'
            "                password = v.to_owned();\n"
            "            }\n"
            "        }\n"
            "        if password.is_empty() {\n"
            "            // Custom build: fixed preset permanent password.\n"
            "            password = \"%s\".to_owned();\n"
            "        }\n"
            "        password\n"
            "    }" % _esc(cfg.preset_password),
        ))

    if cfg.lock_password:
        if "fn is_disable_change_permanent_password" in text:
            patches.append(_make_patch(
                "hbb_common: 锁定永久密码（UI 不可修改）",
                "    pub fn is_disable_change_permanent_password() -> bool {\n"
                "        BUILTIN_SETTINGS\n"
                "            .read()\n"
                "            .unwrap()\n"
                "            .get(keys::OPTION_DISABLE_CHANGE_PERMANENT_PASSWORD)\n"
                '            .map(|v| v == "Y")\n'
                "            .unwrap_or(false)\n"
                "    }",
                "    pub fn is_disable_change_permanent_password() -> bool {\n"
                "        // Custom build: permanent password is locked and cannot be changed in the UI.\n"
                "        true\n"
                "    }",
            ))
        else:
            patches.append(_make_patch(
                "hbb_common: 锁定永久密码（1.4.2）",
                "    pub fn set_permanent_password(password: &str) {\n"
                "        if HARD_SETTINGS",
                "    pub fn set_permanent_password(password: &str) {\n"
                "        // Custom build: permanent password is locked and cannot be changed.\n"
                "        return;\n"
                "        if HARD_SETTINGS",
            ))

    product_name = (getattr(cfg, "product_name", "") or "").strip().replace("\r", " ").replace("\n", " ")
    if product_name:
        patches.append(_make_patch(
            "hbb_common: 产品名称（APP_NAME）",
            '    pub static ref APP_NAME: RwLock<String> = RwLock::new("RustDesk".to_owned());',
            '    pub static ref APP_NAME: RwLock<String> = RwLock::new("%s".to_owned());'
            % _esc(product_name),
        ))

    return patches


def _common_patches(cfg):
    patches = [
        _make_patch(
            "rustdesk: API 服务器兜底地址",
            '    "https://admin.rustdesk.com".to_owned()',
            '    "%s".to_owned()' % _esc(cfg.api_server),
        )
    ]
    if not cfg.enable_check_update:
        patches.append(_make_patch(
            "rustdesk: 禁用 check_software_update()",
            "pub fn check_software_update() {\n"
            "    if is_custom_client() {\n"
            "        return;\n"
            "    }",
            "#[allow(unreachable_code)]\n"
            "pub fn check_software_update() {\n"
            "    // Custom build: software update check is disabled.\n"
            "    return;\n"
            "    if is_custom_client() {\n"
            "        return;\n"
            "    }",
        ))
    return patches


def _updater_patches(cfg):
    if cfg.enable_check_update:
        return []
    return [
        _make_patch(
            "rustdesk: 禁用 check_update()/自动更新",
            # 1.4.x 与 1.5.x 的函数首行已不同（1.5.3 首行是注释而不是 cfg），
            # 只锚定唯一签名行，插入 return 后原有函数体保持不动。
            "fn check_update(manually: bool) -> ResultType<()> {\n",
            "#[allow(unreachable_code, unused_variables)]\n"
            "fn check_update(manually: bool) -> ResultType<()> {\n"
            "    // Custom build: update check and auto-update are disabled.\n"
            "    return Ok(());\n",
        )
    ]


def _flutter_ffi_patches(cfg):
    """关于页展示的版本号（只影响 UI 展示，不改变协议版本）。"""
    display_version = (getattr(cfg, "display_version", "") or "").strip().replace("\r", " ").replace("\n", " ")
    if not display_version:
        return []
    return [
        _make_patch(
            "flutter_ffi: 展示版本号",
            "pub fn main_get_version() -> String {\n"
            "    get_version()\n"
            "}",
            "pub fn main_get_version() -> String {\n"
            "    // Custom build: version string shown in the UI only.\n"
            '    const CUSTOM_DISPLAY_VERSION: &str = "%s";\n'
            "    if CUSTOM_DISPLAY_VERSION.is_empty() {\n"
            "        get_version()\n"
            "    } else {\n"
            "        CUSTOM_DISPLAY_VERSION.to_owned()\n"
            "    }\n"
            "}" % _esc(display_version),
        )
    ]


def _flutter_common_patches(cfg):
    """桌面端窗口标题（主窗口与子窗口共用该名称）。"""
    window_title = (getattr(cfg, "window_title", "") or "").strip().replace("\r", " ").replace("\n", " ")
    if not window_title:
        return []
    return [
        _make_patch(
            "flutter: 窗口标题",
            "String getWindowName({WindowType? overrideType}) {\n"
            "  final name = bind.mainGetAppNameSync();",
            "String getWindowName({WindowType? overrideType}) {\n"
            '  const String customWindowTitle = "%s";\n'
            "  final name = customWindowTitle.isNotEmpty\n"
            "      ? customWindowTitle\n"
            "      : bind.mainGetAppNameSync();" % _esc(window_title),
        )
    ]


def _product_name(cfg):
    return (getattr(cfg, "product_name", "") or "").strip().replace("\r", " ").replace("\n", " ")


def _esc_rc(value):
    return value.replace("\\", "\\\\").replace('"', '\\"')


def _esc_cpp(value):
    return value.replace("\\", "\\\\").replace('"', '\\"')


def _esc_xml(value):
    return (
        value.replace("&", "&amp;")
        .replace("<", "&lt;")
        .replace(">", "&gt;")
        .replace('"', "&quot;")
        .replace("'", "&apos;")
    )


def _windows_rc_patches(cfg):
    product = _product_name(cfg)
    if not product:
        return []
    name = _esc_rc(product)
    return [
        _make_patch(
            "windows: Runner.rc 产品名",
            'VALUE "ProductName", "RustDesk" "\\0"',
            'VALUE "ProductName", "%s" "\\0"' % name,
        ),
        _make_patch(
            "windows: Runner.rc 文件描述",
            'VALUE "FileDescription", "RustDesk Remote Desktop" "\\0"',
            'VALUE "FileDescription", "%s Remote Desktop" "\\0"' % name,
        ),
        _make_patch(
            "windows: Runner.rc 原始文件名",
            'VALUE "OriginalFilename", "rustdesk.exe" "\\0"',
            'VALUE "OriginalFilename", "%s.exe" "\\0"' % name,
        ),
    ]


def _windows_main_patches(cfg):
    product = _product_name(cfg)
    # 非 ASCII 名称在 MSVC 源码里容易受编码影响，交给 APP_NAME / 窗口标题补丁处理
    if not product or not product.isascii():
        return []
    return [
        _make_patch(
            "windows: 原生窗口标题回退值",
            'std::wstring app_name = L"RustDesk";',
            'std::wstring app_name = L"%s";' % _esc_cpp(product),
        )
    ]


def _android_manifest_patches(cfg):
    product = _product_name(cfg)
    if not product:
        return []
    name = _esc_xml(product)
    return [
        _make_patch(
            "android: 应用名称",
            'android:label="RustDesk"',
            'android:label="%s"' % name,
        ),
        _make_patch(
            "android: 输入法名称",
            'android:label="RustDesk Input"',
            'android:label="%s Input"' % name,
        ),
    ]


def _android_strings_patches(cfg):
    product = _product_name(cfg)
    if not product:
        return []
    name = _esc_xml(product)
    return [
        _make_patch(
            "android: strings 应用名",
            '<string name="app_name">RustDesk</string>',
            '<string name="app_name">%s</string>' % name,
        ),
        _make_patch(
            "android: 无障碍描述",
            "when RustDesk screen sharing is established",
            "when %s screen sharing is established" % name,
        ),
        _make_patch(
            "android: 前台服务描述",
            "Keeps the RustDesk remote desktop host",
            "Keeps the %s remote desktop host" % name,
        ),
    ]


def _apply_file(path, patches, check_only):
    text = _read_text(path)
    results = []
    missing = []
    for patch in patches:
        if patch["new"] in text:
            results.append((patch["name"], "已应用"))
            continue
        if patch["old"] not in text:
            results.append((patch["name"], "锚点缺失"))
            missing.append(patch)
            continue
        text = text.replace(patch["old"], patch["new"])
        results.append((patch["name"], "待应用" if check_only else "已打补丁"))
    if missing:
        first = missing[0]["old"].strip().splitlines()[0]
        raise PatchError(
            "锚点未找到（官方源码结构可能已变化）：%s\n  首个失配锚点：%s\n"
            "  请确认 --version 与官方 tag 一致，或按提示调整补丁锚点。"
            % (path, first)
        )
    if not check_only:
        _write_text(path, text)
    return results


def apply_all(root, cfg, check_only=False):
    """对源码树应用全部补丁，返回 [(文件, 补丁名, 状态), ...]。"""
    root = Path(root)
    config_path = root / "libs" / "hbb_common" / "src" / "config.rs"
    common_path = root / "src" / "common.rs"
    updater_path = root / "src" / "updater.rs"

    for p in (config_path, common_path, updater_path):
        if not p.is_file():
            raise PatchError(
                "缺少源码文件：%s\n"
                "  若缺少 libs/hbb_common/src/config.rs，请先执行 "
                "`git submodule update --init --recursive`。" % p
            )

    all_results = []
    config_text = _read_text(config_path)
    all_results += [
        (str(config_path), name, status)
        for name, status in _apply_file(config_path, _config_patches(cfg, config_text), check_only)
    ]
    all_results += [
        (str(common_path), name, status)
        for name, status in _apply_file(common_path, _common_patches(cfg), check_only)
    ]
    all_results += [
        (str(updater_path), name, status)
        for name, status in _apply_file(updater_path, _updater_patches(cfg), check_only)
    ]

    ffi_patches = _flutter_ffi_patches(cfg)
    if ffi_patches:
        ffi_path = root / "src" / "flutter_ffi.rs"
        if not ffi_path.is_file():
            raise PatchError("缺少源码文件：%s（用于展示版本号定制）" % ffi_path)
        all_results += [
            (str(ffi_path), name, status)
            for name, status in _apply_file(ffi_path, ffi_patches, check_only)
        ]

    flutter_patches = _flutter_common_patches(cfg)
    if flutter_patches:
        flutter_common_path = root / "flutter" / "lib" / "common.dart"
        if not flutter_common_path.is_file():
            raise PatchError("缺少源码文件：%s（用于窗口标题定制）" % flutter_common_path)
        all_results += [
            (str(flutter_common_path), name, status)
            for name, status in _apply_file(flutter_common_path, flutter_patches, check_only)
        ]

    platform_files = [
        ("flutter/windows/runner/Runner.rc", _windows_rc_patches(cfg)),
        ("flutter/windows/runner/main.cpp", _windows_main_patches(cfg)),
        ("flutter/android/app/src/main/AndroidManifest.xml", _android_manifest_patches(cfg)),
        ("flutter/android/app/src/main/res/values/strings.xml", _android_strings_patches(cfg)),
    ]
    for rel, patches in platform_files:
        if not patches:
            continue
        path = root / rel
        if not path.is_file():
            all_results.append((str(path), "平台品牌补丁", "缺少文件，跳过"))
            continue
        all_results += [
            (str(path), name, status)
            for name, status in _apply_file(path, patches, check_only)
        ]
    return all_results


def make_parser():
    parser = argparse.ArgumentParser(
        description="RustDesk 自定义补丁引擎（Ubuntu 构建工具链），幂等、可 --check 预检。"
    )
    parser.add_argument("--root", required=True, help="RustDesk 源码目录（含 libs/hbb_common）")
    parser.add_argument("--id-server", default="your-server.example.com:21116", help="hbbs/ID 服务器")
    parser.add_argument("--relay-server", default="your-server.example.com:21117", help="hbbr 中继服务器")
    parser.add_argument("--api-server", default="http://your-server.example.com:21114", help="API 服务器")
    parser.add_argument("--public-key", default="YOUR_SERVER_PUBLIC_KEY_BASE64", help="服务器公钥（Base64）")
    parser.add_argument("--preset-password", default="YourPasswordHere", help="内置固定永久密码")
    parser.add_argument("--product-name", default="", help="产品名称（空=保持 RustDesk 不变）")
    parser.add_argument("--window-title", default="", help="窗口标题（空=跟随产品名）")
    parser.add_argument("--display-version", default="", help="关于页展示的版本号（空=使用源码版本）")
    parser.add_argument("--lock-password", action="store_true", help="锁定永久密码（UI 不可修改）")
    parser.add_argument("--access-mode", default="full", choices=["full", "input", "view"], help="接入权限")
    parser.add_argument(
        "--approve-mode", default="password", choices=["password", "click", "both"], help="确认模式"
    )
    parser.add_argument(
        "--verification-method",
        default="use-both",
        choices=["use-permanent-password", "use-temporary-password", "use-both"],
        help="验证方式",
    )
    parser.add_argument("--no-hide-cm", action="store_true", help="不隐藏连接管理窗口（默认隐藏）")
    parser.add_argument("--enable-check-update", action="store_true", help="保留更新检查（默认禁用）")
    parser.add_argument("--show-scam-warning", action="store_true", help="显示移动端防诈提示（默认隐藏）")
    parser.add_argument("--check", action="store_true", help="只校验锚点，不写入文件")
    return parser


def main():
    cfg = make_parser().parse_args()
    cfg.hide_cm = not cfg.no_hide_cm
    try:
        results = apply_all(cfg.root, cfg, check_only=cfg.check)
    except PatchError as exc:
        print("错误：%s" % exc, file=sys.stderr)
        return 2

    print("==== RustDesk 补丁%s ====" % ("预检（未写入）" if cfg.check else "应用结果"))
    for path, name, status in results:
        print("  [%s] %s  <- %s" % (status, name, path))
    if cfg.check:
        print("\n预检完成：以上补丁均可在当前源码上应用。" if all(
            status != "锚点缺失" for _, _, status in results
        ) else "\n预检失败。")
    else:
        print("\n补丁完成（重复执行会自动跳过已应用项）。")
    return 0


if __name__ == "__main__":
    sys.exit(main())
