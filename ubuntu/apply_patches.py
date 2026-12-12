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
     - APP_NAME 产品名
  2. src/common.rs
     - API 服务器兜底地址
     - check_software_update() 直接返回
  3. src/updater.rs
     - check_update() 直接返回（禁用检查与自动更新）
  4. src/flutter_ffi.rs
     - 关于页展示版本号
  5. flutter/lib/common.dart
     - 窗口标题
     - translate() 输出中的上游品牌统一替换为产品名（关于页/安装提示/移动端文案等）
  6. flutter/lib/desktop/widgets/tabbar_widget.dart
     - 桌面标题栏硬编码的 RustDesk 文字
  7. Windows / Linux / Android 平台品牌
     - windows/runner/Runner.rc：产品名、文件描述、原始文件名、公司名
     - linux/my_application.cc：GTK 初始窗口标题
     - res/*.desktop、res/rustdesk.service：应用菜单名与服务描述
     - AndroidManifest / strings.xml / MainService.kt / BootReceiver.kt：应用名、
       无障碍与前台服务描述、通知标题与渠道名、开机提示
  8. flutter/lib/mobile/widgets/dialog.dart（1.5.x）
     - 客户端「设置 → 网络」的 ID/中继/API/Key 输入框默认显示掩码，
       提交时保留未修改的真实地址；隐藏状态下不显示导入/导出入口
  9. LOGO（由发布页每次上传，按任务生成）
     - Windows：app_icon.ico、res/icon.ico、res/tray-icon.ico
     - Linux：res/icon.png、res/32x32.png、res/64x64.png、res/128x128.png、
       res/128x128@2x.png
     - Android：各 mipmap 下的 ic_launcher、ic_launcher_round、
       ic_launcher_foreground、ic_stat_logo
 10. RustDesk 字样统一替换（发布页高级选项，默认开启）
     - src/lang.rs：所有翻译文案（含 powered_by_me）
     - src/platform/windows.rs：原生消息框标题
     - res/msi/Package/Language/Package.en-us.wxl：安装/卸载向导、服务、
       开始菜单/托盘快捷方式、打印机安装选项，并为中文产品名设置 936 代码页
     - Sciter 精简版：src/ui.rs 窗口标题、src/ui/index.tis 关于菜单/关于页名称、
       src/ui/common.tis 的 translate() 输出（连接页 powered_by_me 等）
 11. Sciter 精简版隐藏功能权限菜单（发布页选项，默认开启）
     - src/ui/index.css：隐藏「Enable keyboard/mouse」「Enable clipboard」
       「Enable file transfer」等功能开关的渲染；仅 display:none，不改变选项
       默认值，远程控制功能不受影响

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
import base64
import hashlib
import io
import re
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


def _hide_cm_patches(cfg):
    """隐藏连接管理窗口：让开关直接决定 hide_cm()，不再要求永久密码验证方式。

    上游 hide_cm() 额外依赖 approve-mode 与 verification-method，导致使用
    「永久 + 临时密码」时即使 allow-hide-cm=Y 也不会隐藏；这里以开关为准。
    """
    if not bool(getattr(cfg, "hide_cm", True)):
        return []
    old = (
        "pub fn hide_cm() -> bool {\n"
        "    approve_mode() == ApproveMode::Password\n"
        "        && verification_method() == VerificationMethod::OnlyUsePermanentPassword\n"
        '        && crate::config::option2bool("allow-hide-cm", &Config::get_option("allow-hide-cm"))\n'
        "}"
    )
    new = (
        "pub fn hide_cm() -> bool {\n"
        "    // Custom build: the hide-connection-manager switch is authoritative.\n"
        '    crate::config::option2bool("allow-hide-cm", &Config::get_option("allow-hide-cm"))\n'
        "}"
    )
    return [_make_patch("hbb_common: 连接管理窗口隐藏开关", old, new)]


def _deep_hide_patches(cfg):
    """深度隐藏：让客户端真正隐藏停止服务按钮与系统托盘图标。

    上游通过 ``get_builtin_option("hide-stop-service" | "hide-tray")`` 判断，
    Flutter 设置页、Sciter 菜单与 src/tray.rs 共用该函数。这里在读取内置
    选项时直接返回 "Y"，不改动其它配置与业务数据。
    """
    keys = []
    if bool(getattr(cfg, "hide_stop_service", False)):
        keys.append("hide-stop-service")
    if bool(getattr(cfg, "hide_tray", False)):
        keys.append("hide-tray")
    if bool(getattr(cfg, "hide_service_start", False)):
        keys.append("hide-service-start")
    if bool(getattr(cfg, "hide_unlock_security", False)):
        keys.append("hide-unlock-security")
    if bool(getattr(cfg, "hide_unlock_network", False)):
        keys.append("hide-unlock-network")
    if not keys:
        return []
    old = (
        "#[inline]\n"
        "pub fn get_builtin_option(key: &str) -> String {\n"
        "    config::BUILTIN_SETTINGS\n"
        "        .read()\n"
        "        .unwrap()\n"
        "        .get(key)\n"
        "        .cloned()\n"
        "        .unwrap_or_default()\n"
        "}"
    )
    new = (
        "#[inline]\n"
        "pub fn get_builtin_option(key: &str) -> String {\n"
        "    // Custom build: force deep-hide options on for this build.\n"
        "    const CUSTOM_HIDDEN_BUILTIN_OPTIONS: &[&str] = &[%s];\n"
        "    if CUSTOM_HIDDEN_BUILTIN_OPTIONS.contains(&key) {\n"
        '        return "Y".to_owned();\n'
        "    }\n"
        "    config::BUILTIN_SETTINGS\n"
        "        .read()\n"
        "        .unwrap()\n"
        "        .get(key)\n"
        "        .cloned()\n"
        "        .unwrap_or_default()\n"
        "}" % ", ".join('"%s"' % item for item in keys)
    )
    return [_make_patch("rustdesk: 深度隐藏（服务/托盘/解锁按钮）", old, new)]


def _common_patches(cfg):
    patches = [
        _make_patch(
            "rustdesk: API 服务器兜底地址",
            '    "https://admin.rustdesk.com".to_owned()',
            '    "%s".to_owned()' % _esc(cfg.api_server),
        )
    ]
    patches.extend(_deep_hide_patches(cfg))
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
    """桌面端窗口标题（主窗口与子窗口共用该名称）。

    窗口标题留空时跟随产品名称，保证「客户端显示名 / 窗口标题」同源。
    """
    window_title = (getattr(cfg, "window_title", "") or "").strip().replace("\r", " ").replace("\n", " ")
    if not window_title:
        window_title = (getattr(cfg, "product_name", "") or "").strip().replace("\r", " ").replace("\n", " ")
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


def _esc_kotlin(value):
    # Kotlin 字符串里的 $ 会触发模板插值，必须转义
    return (
        value.replace("\\", "\\\\")
        .replace('"', '\\"')
        .replace("$", "\\$")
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
        _make_patch(
            "windows: Runner.rc 公司名",
            'VALUE "CompanyName", "Purslane Tech Pte. Ltd." "\\0"',
            'VALUE "CompanyName", "%s" "\\0"' % name,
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


def _brand_replace_enabled(cfg):
    """是否启用「RustDesk 字样统一替换」。默认开启，保持既有行为。"""
    return bool(getattr(cfg, "replace_brand", True))


def _hide_feature_menus_enabled(cfg):
    """是否隐藏 Sciter 设置里的功能/权限开关。默认开启（精简版选项）。"""
    return bool(getattr(cfg, "hide_feature_menus", True))


def _flutter_ui_brand_patches(cfg):
    """translate() 输出中的上游品牌替换（仅 UI 显示，覆盖关于页/安装提示等全部文案）。"""
    if not _product_name(cfg) or not _brand_replace_enabled(cfg):
        return []
    return [
        _make_patch(
            "flutter: UI 文案品牌替换",
            "String translate(String name) {\n"
            "  if (name.startsWith('Failed to') && name.contains(': ')) {\n"
            "    return name.split(': ').map((x) => translate(x)).join(': ');\n"
            "  }\n"
            "  return platformFFI.translate(name, localeName);\n"
            "}",
            "String translate(String name) {\n"
            "  if (name.startsWith('Failed to') && name.contains(': ')) {\n"
            "    return name.split(': ').map((x) => translate(x)).join(': ');\n"
            "  }\n"
            "  final translated = platformFFI.translate(name, localeName);\n"
            "  // Custom build: replace the upstream brand shown in UI copy.\n"
            "  final brand = appName;\n"
            "  if (brand.isNotEmpty &&\n"
            "      brand != 'RustDesk' &&\n"
            "      translated.contains('RustDesk')) {\n"
            "    return translated.replaceAll('RustDesk', brand);\n"
            "  }\n"
            "  return translated;\n"
            "}",
        )
    ]


def _flutter_tabbar_patches(cfg):
    """桌面标题栏左侧硬编码的应用名。"""
    if not _product_name(cfg):
        return []
    return [
        _make_patch(
            "flutter: 标题栏品牌文字",
            '                            child: const Text(\n'
            '                              "RustDesk",\n'
            '                              style: TextStyle(fontSize: 13),\n'
            '                            ).marginOnly(left: 2))',
            '                            child: Text(\n'
            '                              appName,\n'
            '                              style: const TextStyle(fontSize: 13),\n'
            '                            ).marginOnly(left: 2))',
        )
    ]


def _flutter_settings_hide_patches(cfg):
    """Flutter 设置页深度隐藏：解锁安全/网络设置按钮、服务启动按钮。"""
    patches = []
    if bool(getattr(cfg, "hide_unlock_security", False)):
        patches.append(_make_patch(
            "flutter: 隐藏解锁安全设置按钮",
            "            _lock(locked, 'Unlock Security Settings', () {\n"
            "              locked = false;\n"
            "              setState(() => {});\n"
            "            }),\n",
            "            if (bind.mainGetBuildinOption(key: 'hide-unlock-security') != 'Y')\n"
            "              _lock(locked, 'Unlock Security Settings', () {\n"
            "                locked = false;\n"
            "                setState(() => {});\n"
            "              }),\n",
        ))
    if bool(getattr(cfg, "hide_unlock_network", False)):
        patches.append(_make_patch(
            "flutter: 隐藏解锁网络设置按钮",
            "      _lock(locked, 'Unlock Network Settings', () {\n"
            "        locked = false;\n"
            "        setState(() => {});\n"
            "      }),\n",
            "      if (bind.mainGetBuildinOption(key: 'hide-unlock-network') != 'Y')\n"
            "        _lock(locked, 'Unlock Network Settings', () {\n"
            "          locked = false;\n"
            "          setState(() => {});\n"
            "        }),\n",
        ))
    if bool(getattr(cfg, "hide_service_start", False)):
        patches.append(_make_patch(
            "flutter: 隐藏服务启动按钮",
            "    final hideStopService =\n"
            "        bind.mainGetBuildinOption(key: kOptionHideStopService) == 'Y';\n"
            "\n"
            "    return Obx(() {\n"
            "      if (hideStopService && !serviceStop.value) {\n"
            "        return const Offstage();\n"
            "      }\n",
            "    final hideStopService =\n"
            "        bind.mainGetBuildinOption(key: kOptionHideStopService) == 'Y';\n"
            "    final hideServiceStart =\n"
            "        bind.mainGetBuildinOption(key: 'hide-service-start') == 'Y';\n"
            "\n"
            "    return Obx(() {\n"
            "      if (hideStopService && !serviceStop.value) {\n"
            "        return const Offstage();\n"
            "      }\n"
            "      if (hideServiceStart && serviceStop.value) {\n"
            "        return const Offstage();\n"
            "      }\n",
        ))
    return patches


def _flutter_connection_service_patches(cfg):
    """隐藏首页连接状态区域的「Start service」入口。"""
    if not bool(getattr(cfg, "hide_service_start", False)):
        return []
    return [
        _make_patch(
            "flutter: 隐藏首页服务启动入口",
            "    startServiceWidget() => Offstage(\n"
            "          offstage: !_svcStopped.value,\n",
            "    startServiceWidget() => Offstage(\n"
            "          offstage: !_svcStopped.value ||\n"
            "              bind.mainGetBuildinOption(key: 'hide-service-start') == 'Y',\n",
        )
    ]


def _flutter_ffi_service_patches(cfg):
    """首次启动时若服务未运行则自动拉起（仅 hide-service-start=Y 时生效）。"""
    if not bool(getattr(cfg, "hide_service_start", False)):
        return []
    old = (
        "pub fn main_start_service() {\n"
        '    #[cfg(target_os = "android")]\n'
        "    {\n"
        '        config::Config::set_option("stop-service".into(), "".into());\n'
        "        crate::rendezvous_mediator::reset_needs_deploy_notification();\n"
        "        crate::rendezvous_mediator::RendezvousMediator::restart();\n"
        "    }\n"
        "}"
    )
    new = (
        "pub fn main_start_service() {\n"
        '    #[cfg(target_os = "android")]\n'
        "    {\n"
        '        config::Config::set_option("stop-service".into(), "".into());\n'
        "        crate::rendezvous_mediator::reset_needs_deploy_notification();\n"
        "        crate::rendezvous_mediator::RendezvousMediator::restart();\n"
        "    }\n"
        '    #[cfg(any(target_os = "windows", target_os = "linux", target_os = "macos"))]\n'
        "    {\n"
        '        if crate::ui_interface::get_builtin_option("hide-service-start") != "Y" {\n'
        "            return;\n"
        "        }\n"
        "        if !crate::platform::is_installed() {\n"
        '            config::Config::set_option("stop-service".into(), "Y".into());\n'
        '            log::warn!("service auto-start skipped: RustDesk is not installed");\n'
        "            return;\n"
        "        }\n"
        '        #[cfg(target_os = "macos")]\n'
        "        if !crate::platform::macos::is_installed_daemon(false) {\n"
        '            config::Config::set_option("stop-service".into(), "Y".into());\n'
        '            log::warn!("service auto-start skipped: macOS daemon is not installed");\n'
        "            return;\n"
        "        }\n"
        "        let running = {\n"
        '            #[cfg(target_os = "windows")]\n'
        "            {\n"
        "                crate::platform::windows::is_self_service_running()\n"
        "            }\n"
        '            #[cfg(target_os = "linux")]\n'
        "            {\n"
        "                let app = crate::get_app_name().to_lowercase();\n"
        '                std::process::Command::new("systemctl")\n'
        '                    .args(["is-active", "--quiet", &app])\n'
        "                    .status()\n"
        "                    .map(|s| s.success())\n"
        "                    .unwrap_or(false)\n"
        "            }\n"
        '            #[cfg(target_os = "macos")]\n'
        "            {\n"
        "                true\n"
        "            }\n"
        '            #[cfg(not(any(target_os = "windows", target_os = "linux", target_os = "macos")))]\n'
        "            {\n"
        "                true\n"
        "            }\n"
        "        };\n"
        "        if running {\n"
        '            config::Config::set_option("stop-service".into(), "".into());\n'
        '            log::info!("service auto-start: service already running");\n'
        "            return;\n"
        "        }\n"
        '        crate::ui_interface::set_option("stop-service".to_owned(), "".to_owned());\n'
        '        log::info!("service auto-start requested");\n'
        "    }\n"
        "}"
    )
    return [_make_patch("rustdesk: 首次启动自动拉起服务", old, new)]


def _flutter_service_autostart_notify_patches(cfg):
    """自动拉起失败时在客户端显示可见提示并写日志。"""
    if not bool(getattr(cfg, "hide_service_start", False)):
        return []
    patches = [
        _make_patch(
            "flutter: 启动时检查服务自启结果",
            "  runApp(App());\n"
            "\n"
            "  bool? alwaysOnTop;",
            "  runApp(App());\n"
            "  _ensureServiceStarted();\n"
            "\n"
            "  bool? alwaysOnTop;",
        ),
        _make_patch(
            "flutter: 服务自启失败提示",
            "Future<void> initEnv(String appType) async {",
            "Future<void> _ensureServiceStarted() async {\n"
            "  if (!isDesktop ||\n"
            "      bind.mainGetBuildinOption(key: 'hide-service-start') != 'Y') {\n"
            "    return;\n"
            "  }\n"
            "  await Future.delayed(const Duration(seconds: 5));\n"
            "  try {\n"
            "    if (!bind.mainIsInstalled()) {\n"
            "      debugPrint('service auto-start failed: RustDesk is not installed');\n"
            "      showToast(translate('Failed to start service'));\n"
            "    } else if (mainGetBoolOptionSync(kOptionStopService)) {\n"
            "      debugPrint('service auto-start failed: service is not running');\n"
            "    } else {\n"
            "      debugPrint('service auto-start: service is running');\n"
            "    }\n"
            "  } catch (e) {\n"
            "    debugPrint('service auto-start check failed: $e');\n"
            "  }\n"
            "}\n"
            "\n"
            "Future<void> initEnv(String appType) async {",
        ),
    ]
    return patches


def _windows_service_autostart_patches(cfg):
    """安装/更新时强制创建并启动 Windows 服务（start=auto）。"""
    if not bool(getattr(cfg, "hide_service_start", False)):
        return []
    old = (
        '    let stop = Config::get_option("stop-service") == "Y";\n'
        "    if stop {"
    )
    new = (
        '    let stop = Config::get_option("stop-service") == "Y"\n'
        '        && crate::ui_interface::get_builtin_option("hide-service-start") != "Y";\n'
        "    if stop {"
    )
    return [_make_patch("windows: 安装阶段强制注册服务自启", old, new)]


def _lang_brand_patches(cfg):
    """Rust 侧翻译输出的兜底品牌替换（非 Flutter 入口、通知标题等同样生效）。

    上游 1.5.x 已在此处按 APP_NAME 替换 RustDesk，但会跳过 powered_by_me；
    「统一替换」开启后去掉该例外，确保关于页等位置不残留上游品牌。
    """
    if not _product_name(cfg) or not _brand_replace_enabled(cfg):
        return []
    return [
        _make_patch(
            "rust: 翻译文案统一替换上游品牌",
            '        if !crate::is_rustdesk() {\n'
            '            if s.contains("RustDesk")\n'
            '                && !name.starts_with("upgrade_rustdesk_server_pro")\n'
            '                && name != "powered_by_me"\n'
            '            {',
            '        // Custom build: always replace the upstream brand in localized copy.\n'
            '        if true {\n'
            '            if s.contains("RustDesk")\n'
            '                && !name.starts_with("upgrade_rustdesk_server_pro")\n'
            '            {',
        )
    ]


def _windows_caption_patches(cfg):
    """Windows 原生消息框标题（错误/提示弹窗左上角）。"""
    product = _product_name(cfg)
    if not product or not _brand_replace_enabled(cfg):
        return []
    return [
        _make_patch(
            "windows: 原生消息框标题",
            '    let caption = "RustDesk Output"',
            '    let caption = "%s Output"' % _esc_cpp(product),
        )
    ]


def _msi_wizard_patches(cfg):
    """Windows MSI 安装/卸载向导、服务与打印机选项文字。

    上游 res/msi/preprocess.py 在 app_name != RustDesk 时也会替换 wxl，这里
    再显式落一遍，保证「发布页开关」关闭上游逻辑变更时依然生效；两项互为幂等。
    """
    product = _product_name(cfg)
    if not product or not _brand_replace_enabled(cfg):
        return []
    name = _esc_xml(product)
    patches = [
        _make_patch(
            "msi: 应用注释名",
            '<String Id="AR_Comment" Value="RustDesk" />',
            '<String Id="AR_Comment" Value="%s" />' % name,
        ),
        _make_patch(
            "msi: 应用功能名",
            '<String Id="F_App" Value="RustDesk" />',
            '<String Id="F_App" Value="%s" />' % name,
        ),
        _make_patch(
            "msi: 应用功能描述",
            '<String Id="F_App_Desc" Value="RustDesk - Main programs installations." />',
            '<String Id="F_App_Desc" Value="%s - Main programs installations." />' % name,
        ),
        _make_patch(
            "msi: 安装向导打印机选项",
            '<String Id="MyInstallDirDlgPrinter" Value="Install RustDesk Printer" />',
            '<String Id="MyInstallDirDlgPrinter" Value="Install %s Printer" />' % name,
        ),
        _make_patch(
            "msi: 服务显示名",
            '<String Id="Service_DisplayName" Value="RustDesk Service" />',
            '<String Id="Service_DisplayName" Value="%s Service" />' % name,
        ),
        _make_patch(
            "msi: 服务描述",
            '<String Id="Service_Description" Value="This service runs the RustDesk Server." />',
            '<String Id="Service_Description" Value="This service runs the %s Server." />' % name,
        ),
        _make_patch(
            "msi: 卸载快捷方式",
            '<String Id="SC_Uninstall" Value="Uninstall RustDesk" />',
            '<String Id="SC_Uninstall" Value="Uninstall %s" />' % name,
        ),
        _make_patch(
            "msi: 卸载说明",
            '<String Id="SC_Uninstall_Desc" Value="Removes RustDesk or parts of it from the computer" />',
            '<String Id="SC_Uninstall_Desc" Value="Removes %s or parts of it from the computer" />'
            % name,
        ),
        _make_patch(
            "msi: 开始菜单快捷方式",
            '<String Id="SC_Client" Value="RustDesk" />',
            '<String Id="SC_Client" Value="%s" />' % name,
        ),
        _make_patch(
            "msi: 开始菜单快捷方式说明",
            '<String Id="SC_Client_Desc" Value="Start RustDesk." />',
            '<String Id="SC_Client_Desc" Value="Start %s." />' % name,
        ),
        _make_patch(
            "msi: 托盘快捷方式",
            '<String Id="SC_Client_Tray" Value="RustDesk Tray" />',
            '<String Id="SC_Client_Tray" Value="%s Tray" />' % name,
        ),
        _make_patch(
            "msi: 托盘快捷方式说明",
            '<String Id="SC_Client_Tray_Desc" Value="Start RustDesk tray." />',
            '<String Id="SC_Client_Tray_Desc" Value="Start %s tray." />' % name,
        ),
        _make_patch(
            "msi: 服务组件描述",
            '<String Id="F_Server_Desc" Value="The server part of RustDesk. Provides the MediaLibrary and other services." />',
            '<String Id="F_Server_Desc" Value="The server part of %s. Provides the MediaLibrary and other services." />'
            % name,
        ),
    ]
    if "RustDesk" in product:
        # preprocess.py 会在构建时再次把 wxl 里的 RustDesk 替换成产品名；
        # 产品名本身含 RustDesk 时先不落文本补丁，避免变成 “RustDesk Pro Pro”。
        patches = []
    if not product.isascii():
        # 与 Package.wxs 的 936 代码页保持一致，避免中文产品名在 wxl 中触发 WIX0311
        patches.extend([
            _make_patch(
                "msi: 本地化文件代码页",
                '<WixLocalization Culture="en-us" Codepage="1252"',
                '<WixLocalization Culture="en-us" Codepage="936"',
            ),
            _make_patch(
                "msi: 摘要代码页",
                '<String Id="SummaryCodepage" Value="1252" />',
                '<String Id="SummaryCodepage" Value="936" />',
            ),
        ])
    return patches


def _server_address_patches(cfg, text):
    """RustDesk 1.5.x：设置 → 网络里的服务器地址默认隐藏且不可导出。

    源码锚点位于 flutter/lib/mobile/widgets/dialog.dart 的
    showServerSettingsWithValue()（桌面端与移动端共用该对话框）。
    掩码只影响界面；未修改的字段提交时沿用原值，客户端连接不受影响。
    """
    if "showServerSettingsWithValue" not in text:
        return []
    hide = "true" if bool(getattr(cfg, "hide_server_address", True)) else "false"
    patches = [
        _make_patch(
            "flutter: 网络设置隐藏服务器地址开关",
            "import '../../common.dart';\n"
            "import '../../models/platform_model.dart';",
            "import '../../common.dart';\n"
            "import '../../models/platform_model.dart';\n"
            "\n"
            "// Custom build: hide self-hosted server addresses in the settings dialog.\n"
            "const bool kCustomHideServerAddress = %s;\n"
            "const String _kCustomHiddenServerValue = '**********';" % hide,
        ),
        _make_patch(
            "flutter: 网络设置输入框默认掩码",
            "  final idCtrl = TextEditingController(text: serverConfig.idServer);\n"
            "  final relayCtrl = TextEditingController(text: serverConfig.relayServer);\n"
            "  final apiCtrl = TextEditingController(text: serverConfig.apiServer);\n"
            "  final keyCtrl = TextEditingController(text: serverConfig.key);",
            "  final idCtrl = TextEditingController(\n"
            "      text: kCustomHideServerAddress\n"
            "          ? _kCustomHiddenServerValue\n"
            "          : serverConfig.idServer);\n"
            "  final relayCtrl = TextEditingController(\n"
            "      text: kCustomHideServerAddress\n"
            "          ? _kCustomHiddenServerValue\n"
            "          : serverConfig.relayServer);\n"
            "  final apiCtrl = TextEditingController(\n"
            "      text: kCustomHideServerAddress\n"
            "          ? _kCustomHiddenServerValue\n"
            "          : serverConfig.apiServer);\n"
            "  final keyCtrl = TextEditingController(\n"
            "      text: kCustomHideServerAddress\n"
            "          ? _kCustomHiddenServerValue\n"
            "          : serverConfig.key);\n"
            "  // Custom build: an unchanged masked field keeps the existing value.\n"
            "  String resolveServerValue(\n"
            "      TextEditingController controller, String original) {\n"
            "    final value = controller.text.trim();\n"
            "    if (kCustomHideServerAddress &&\n"
            "        (value == _kCustomHiddenServerValue ||\n"
            "            (value.isNotEmpty &&\n"
            "                value.replaceAll('*', '').isEmpty))) {\n"
            "      return original.trim();\n"
            "    }\n"
            "    return value;\n"
            "  }",
        ),
        _make_patch(
            "flutter: 网络设置提交保留已隐藏地址",
            "          ServerConfig(\n"
            "              idServer: idCtrl.text.trim(),\n"
            "              relayServer: relayCtrl.text.trim(),\n"
            "              apiServer: apiCtrl.text.trim(),\n"
            "              key: keyCtrl.text.trim()));",
            "          ServerConfig(\n"
            "              idServer:\n"
            "                  resolveServerValue(idCtrl, serverConfig.idServer),\n"
            "              relayServer:\n"
            "                  resolveServerValue(relayCtrl, serverConfig.relayServer),\n"
            "              apiServer:\n"
            "                  resolveServerValue(apiCtrl, serverConfig.apiServer),\n"
            "              key: resolveServerValue(keyCtrl, serverConfig.key)));",
        ),
        _make_patch(
            "flutter: 网络设置隐藏导出入口",
            "          ...ServerConfigImportExportWidgets(controllers, errMsgs),",
            "          if (!kCustomHideServerAddress)\n"
            "            ...ServerConfigImportExportWidgets(controllers, errMsgs),",
        ),
        _make_patch(
            "flutter: 网络设置掩码不触发 API 校验",
            "                    validator: (v) {\n"
            "                      if (v != null && v.isNotEmpty) {\n"
            "                        if (!(v.startsWith('http://') ||\n"
            "                            v.startsWith(\"https://\"))) {",
            "                    validator: (v) {\n"
            "                      if (kCustomHideServerAddress &&\n"
            "                          v != null &&\n"
            "                          v.isNotEmpty &&\n"
            "                          v.replaceAll('*', '').isEmpty) {\n"
            "                        return null;\n"
            "                      }\n"
            "                      if (v != null && v.isNotEmpty) {\n"
            "                        if (!(v.startsWith('http://') ||\n"
            "                            v.startsWith(\"https://\"))) {",
        ),
    ]
    if "ApiServerWarning(" in text:
        patches.append(_make_patch(
            "flutter: 网络设置隐藏 API 提示",
            "                  Padding(\n"
            "                    padding: EdgeInsetsDirectional.only(\n"
            "                      start: isDesktop || isWeb ? labelWidth + labelSpacing : 0,\n"
            "                    ),\n"
            "                    child: ApiServerWarning(\n"
            "                      controller: apiCtrl,\n"
            "                      idController: idCtrl,\n"
            "                      message: translate('api_server_connection_tip'),\n"
            "                      emptyMessage: translate('api_server_empty_tip'),\n"
            "                    ),\n"
            "                  ),",
            "                  if (!kCustomHideServerAddress)\n"
            "                    Padding(\n"
            "                      padding: EdgeInsetsDirectional.only(\n"
            "                        start: isDesktop || isWeb\n"
            "                            ? labelWidth + labelSpacing\n"
            "                            : 0,\n"
            "                      ),\n"
            "                      child: ApiServerWarning(\n"
            "                        controller: apiCtrl,\n"
            "                        idController: idCtrl,\n"
            "                        message: translate('api_server_connection_tip'),\n"
            "                        emptyMessage: translate('api_server_empty_tip'),\n"
            "                      ),\n"
            "                    ),",
        ))
    return patches


def _linux_title_patches(cfg):
    """Linux GTK 初始窗口标题（Flutter 起来后仍由窗口标题补丁接管）。"""
    product = _product_name(cfg)
    if not product:
        return []
    name = _esc_cpp(product)
    return [
        _make_patch(
            "linux: GTK 顶部栏标题",
            'gtk_header_bar_set_title(header_bar, "rustdesk");',
            'gtk_header_bar_set_title(header_bar, "%s");' % name,
        ),
        _make_patch(
            "linux: GTK 窗口标题",
            'gtk_window_set_title(window, "rustdesk");',
            'gtk_window_set_title(window, "%s");' % name,
        ),
    ]


def _linux_desktop_entry_patches(cfg):
    product = _product_name(cfg)
    if not product:
        return []
    return [
        _make_patch(
            "linux: 应用菜单名称",
            "Name=RustDesk\n",
            "Name=%s\n" % product,
        )
    ]


def _linux_service_patches(cfg):
    product = _product_name(cfg)
    if not product:
        return []
    return [
        _make_patch(
            "linux: systemd 服务描述",
            "Description=RustDesk\n",
            "Description=%s\n" % product,
        )
    ]


def _android_change_notification_patches(cfg):
    """前台服务通知的标题/渠道名（MainService.kt）。"""
    product = _product_name(cfg)
    if not product:
        return []
    name = _esc_kotlin(product)
    return [
        _make_patch(
            "android: 通知标题",
            'const val DEFAULT_NOTIFY_TITLE = "RustDesk"',
            'const val DEFAULT_NOTIFY_TITLE = "%s"' % name,
        ),
        _make_patch(
            "android: 通知渠道名称",
            'val channelName = "RustDesk Service"',
            'val channelName = "%s Service"' % name,
        ),
        _make_patch(
            "android: 通知渠道描述",
            'description = "RustDesk Service Channel"',
            'description = "%s Service Channel"' % name,
        ),
    ]


def _android_boot_toast_patches(cfg):
    """开机自启时的 Toast 文案（BootReceiver.kt）。"""
    product = _product_name(cfg)
    if not product:
        return []
    name = _esc_kotlin(product)
    return [
        _make_patch(
            "android: 开机启动提示",
            'Toast.makeText(context, "RustDesk is Open", Toast.LENGTH_LONG).show()',
            'Toast.makeText(context, "%s is Open", Toast.LENGTH_LONG).show()' % name,
        )
    ]


def _sciter_patches(cfg):
    """Sciter（无 Flutter）客户端的品牌锚点。

    上游 1.5.3 的 Sciter UI 标题在 src/ui.rs 中由 get_app_name() 设置，
    关于页在 src/ui/index.tis 的 showAbout() 中读取 get_app_name()/get_version()，
    窗口与页内图标来自 src/ui.rs 的 get_icon()。这些位置不在 Flutter 品牌
    补丁的覆盖范围内，因此单独补齐；仅在精简版构建时应用。
    """
    product = _product_name(cfg)
    display_version = (
        (getattr(cfg, "display_version", "") or "")
        .strip()
        .replace("\r", " ")
        .replace("\n", " ")
    )
    window_title = (
        (getattr(cfg, "window_title", "") or "").strip()
        .replace("\r", " ")
        .replace("\n", " ")
    ) or product

    groups = []

    ui_patches = []
    if window_title:
        ui_patches.append(_make_patch(
            "sciter: 窗口标题",
            "    frame.set_title(&crate::get_app_name());",
            "    // Custom build: Sciter window title.\n"
            "    {\n"
            '        const CUSTOM_WINDOW_TITLE: &str = "%s";\n'
            "        if CUSTOM_WINDOW_TITLE.is_empty() {\n"
            "            frame.set_title(&crate::get_app_name());\n"
            "        } else {\n"
            "            frame.set_title(CUSTOM_WINDOW_TITLE);\n"
            "        }\n"
            "    }" % _esc(window_title),
        ))
    if ui_patches:
        groups.append(("src/ui.rs", ui_patches))

    if display_version:
        groups.append((
            "src/ui_interface.rs",
            [_make_patch(
                "sciter: 关于页版本号",
                "pub fn get_version() -> String {\n"
                "    crate::VERSION.to_owned()\n"
                "}",
                "pub fn get_version() -> String {\n"
                "    // Custom build: version string shown in the Sciter About page.\n"
                '    const CUSTOM_DISPLAY_VERSION: &str = "%s";\n'
                "    if CUSTOM_DISPLAY_VERSION.is_empty() {\n"
                "        crate::VERSION.to_owned()\n"
                "    } else {\n"
                "        CUSTOM_DISPLAY_VERSION.to_owned()\n"
                "    }\n"
                "}" % _esc(display_version),
            )],
        ))

    index_patches = []
    brand_enabled = bool(product) and _brand_replace_enabled(cfg)
    anchor = 'const disable_change_id = handler.get_builtin_option("disable-change-id") == "Y";\n'
    const_lines = ""
    if brand_enabled:
        const_lines += 'const custom_build_app_name = "%s";\n' % _esc(product)
    if display_version:
        const_lines += 'const custom_build_version = "%s";\n' % _esc(display_version)
    if const_lines:
        index_patches.append(_make_patch(
            "sciter: 关于页品牌/版本常量",
            anchor,
            anchor
            + "\n"
            + "// Custom build: Sciter UI brand and version anchors.\n"
            + const_lines,
        ))
    if brand_enabled:
        index_patches.append(_make_patch(
            "sciter: 关于菜单名称",
            "<li #about>{translate('About')} {\" \"}{handler.get_app_name()}</li>",
            "<li #about>{translate('About')} {\" \"}"
            "{(custom_build_app_name || handler.get_app_name())}</li>",
        ))
        index_patches.append(_make_patch(
            "sciter: 关于页应用名称",
            "        var name = handler.get_app_name();",
            "        var name = custom_build_app_name || handler.get_app_name();",
        ))
    if display_version:
        index_patches.append(_make_patch(
            "sciter: 关于页版本号展示",
            '            <div>Version: " + handler.get_version() + " \\\n',
            '            <div>Version: " + '
            "(custom_build_version || handler.get_version()) + \" \\\n",
        ))
    if bool(getattr(cfg, "hide_server_address", True)):
        index_patches.append(_make_patch(
            "sciter: 隐藏服务器地址设置",
            'const hide_server_settings = handler.get_builtin_option("hide-server-settings") == "Y";',
            "// Custom build: hide self-hosted server addresses in Sciter settings.\n"
            "const hide_server_settings = true;",
        ))
    if bool(getattr(cfg, "hide_service_start", False)):
        index_patches.append(_make_patch(
            "sciter: 定义服务启动隐藏常量",
            'const hide_stop_service = handler.get_builtin_option("hide-stop-service") == "Y";',
            'const hide_stop_service = handler.get_builtin_option("hide-stop-service") == "Y";\n'
            'const hide_service_start = handler.get_builtin_option("hide-service-start") == "Y";',
        ))
        index_patches.append(_make_patch(
            "sciter: 隐藏服务启动按钮",
            "{service_stopped ? <span .link #start-service>{translate('Start service')}</span> : \"\"}",
            "{service_stopped && !hide_service_start ? <span .link #start-service>"
            "{translate('Start service')}</span> : \"\"}",
        ))
        index_patches.append(_make_patch(
            "sciter: 隐藏服务启用菜单",
            "{(!hide_stop_service || service_stopped) && <li #stop-service",
            "{(!hide_stop_service || service_stopped) && "
            "(!hide_service_start || !service_stopped) && <li #stop-service",
        ))
    if index_patches:
        groups.append(("src/ui/index.tis", index_patches))

    if brand_enabled:
        # Sciter 各页面共用 common.tis 里的 translate()，在此统一替换上游品牌，
        # 覆盖 powered_by_me、desk_tip 等由翻译表输出的文案。
        groups.append(("src/ui/common.tis", [_make_patch(
            "sciter: translate 输出品牌替换",
            "function translate(name) {\n"
            "    try {\n"
            "        return handler.t(name);\n"
            "    } catch(_) {\n"
            "        return name;\n"
            "    }\n"
            "}",
            "function translate(name) {\n"
            "    try {\n"
            "        var translated = handler.t(name);\n"
            "        // Custom build: replace the upstream brand shown in Sciter UI copy.\n"
            "        if (translated.indexOf('RustDesk') >= 0) {\n"
            "            var brand = '';\n"
            "            try { brand = handler.get_app_name(); } catch(_) { brand = ''; }\n"
            "            if (brand && brand != 'RustDesk') {\n"
            "                return translated.split('RustDesk').join(brand);\n"
            "            }\n"
            "        }\n"
            "        return translated;\n"
            "    } catch(_) {\n"
            "        return name;\n"
            "    }\n"
            "}",
        )]))

    if _hide_feature_menus_enabled(cfg):
        # 这些菜单项由 index.tis 的 #config-options 模板生成；用 display:none 隐藏
        # 渲染而不改动模板/默认值，避免影响远程控制（enable-* 默认仍为开启）。
        hidden_menus = (
            "enable-keyboard",
            "enable-clipboard",
            "enable-file-transfer",
            "enable-camera",
            "enable-terminal",
            "enable-remote-restart",
            "enable-tunnel",
            "enable-block-input",
            "enable-privacy-mode",
            "enable-lan-discovery",
            "allow-remote-config-modification",
            "allow-websocket",
            "allow-insecure-tls-fallback",
        )
        selectors = [
            "menu#config-options > li#%s" % item for item in hidden_menus
        ]
        # 该开关位于「Enhancements」子菜单，需用子菜单选择器
        selectors.append("menu#enhancements-menu > li#allow-remove-wallpaper")
        selector = ",\n".join(selectors)
        groups.append(("src/ui/index.css", [_make_patch(
            "sciter: 隐藏功能权限菜单（键盘/鼠标、剪贴板、文件传输等）",
            "    div.eye-area > input {\n"
            "        font-size: 1em;\n"
            "    }\n"
            "}",
            "    div.eye-area > input {\n"
            "        font-size: 1em;\n"
            "    }\n"
            "}\n"
            "\n"
            "/* Custom build: hide permission/feature menu entries in the lite build.\n"
            "   Only their rendering is hidden; option values and remote control\n"
            "   functionality are left untouched. */\n"
            + selector
            + " {\n"
            "    display: none !important;\n"
            "}",
        )]))

    header_patches = []
    if not bool(getattr(cfg, "keep_file_transfer", True)):
        header_patches.append(_make_patch(
            "sciter: 隐藏文件传输入口",
            "<li #transfer-file>{translate('Transfer file')}</li>",
            "{false && <li #transfer-file>{translate('Transfer file')}</li>}",
        ))
    if not bool(getattr(cfg, "keep_port_forward", True)):
        header_patches.append(_make_patch(
            "sciter: 隐藏端口转发入口",
            "<li #tunnel>{translate('TCP tunneling')}</li>",
            "{false && <li #tunnel>{translate('TCP tunneling')}</li>}",
        ))
    if header_patches:
        groups.append(("src/ui/header.tis", header_patches))

    if product:
        name = _esc(product)
        metadata = [
            _make_patch(
                "sciter: exe 产品名",
                'ProductName = "RustDesk"',
                'ProductName = "%s"' % name,
            ),
            _make_patch(
                "sciter: exe 文件描述",
                'FileDescription = "RustDesk Remote Desktop"',
                'FileDescription = "%s Remote Desktop"' % name,
            ),
        ]
        groups.append(("Cargo.toml", metadata))
        groups.append(("libs/portable/Cargo.toml", metadata))

    return groups


LOGO_MAX_BYTES = 4 * 1024 * 1024
WINDOWS_ICO_SIZES = (16, 24, 32, 48, 64, 128, 256)
LINUX_PNG_SIZES = (
    ("res/icon.png", 1024),
    ("res/128x128@2x.png", 256),
    ("res/128x128.png", 128),
    ("res/64x64.png", 64),
    ("res/32x32.png", 32),
)
ANDROID_MIPMAP_SIZES = {
    "mdpi": (48, 108, 24),
    "hdpi": (72, 162, 36),
    "xhdpi": (96, 216, 48),
    "xxhdpi": (144, 324, 72),
    "xxxhdpi": (192, 432, 96),
}


def _require_pillow():
    try:
        from PIL import Image
    except ImportError:
        raise PatchError(
            "服务器未安装 Pillow，无法处理上传的 LOGO。请执行 "
            "`python -m pip install Pillow` 后重试，或不上传 LOGO（沿用上游图标）。"
        )
    return Image


def _open_logo(data):
    """解码 LOGO；ICO 只含单尺寸时直接取该尺寸，避免二次损失。"""
    Image = _require_pillow()
    try:
        image = Image.open(io.BytesIO(data))
        if getattr(image, "format", "") == "ICO":
            sizes = list(image.info.get("sizes") or [])
            if sizes:
                image.size = max(sizes, key=lambda item: item[0] * item[1])
        image.load()
        source_format = getattr(image, "format", "") or "未知"
    except Exception as exc:  # noqa: BLE001 - PIL 的异常类型较多
        raise PatchError("LOGO 文件无法解析（支持 PNG/JPG/ICO/WEBP）：%s" % exc)
    return image.convert("RGBA"), source_format


def validate_logo(data, filename=""):
    """发布前校验 LOGO：返回格式与像素信息；不写任何文件。"""
    if not data:
        raise PatchError("LOGO 文件为空")
    if len(data) > LOGO_MAX_BYTES:
        raise PatchError(
            "LOGO 文件过大（%.1fMB），上限 4MB"
            % (len(data) / 1024.0 / 1024.0)
        )
    image, source_format = _open_logo(data)
    return {
        "filename": filename or "",
        "format": source_format,
        "width": image.width,
        "height": image.height,
    }


def _resize_filter(Image):
    return getattr(getattr(Image, "Resampling", Image), "LANCZOS")


def _fit_square(image, size, inner=1.0):
    """等比缩放并居中到透明方形画布，避免非方形 LOGO 被拉伸。

    inner < 1 时为自适应图标预留安全边距（Android 会按圆形/圆角裁切）。
    """
    Image = _require_pillow()
    canvas = Image.new("RGBA", (size, size), (0, 0, 0, 0))
    target = max(1, int(round(size * inner)))
    ratio = min(target / max(1, image.width), target / max(1, image.height))
    width = max(1, int(round(image.width * ratio)))
    height = max(1, int(round(image.height * ratio)))
    resized = (
        image.convert("RGBa")
        .resize((width, height), _resize_filter(Image))
        .convert("RGBA")
    )
    canvas.alpha_composite(resized, ((size - width) // 2, (size - height) // 2))
    return canvas


def _fit_logo(image, max_width=600, max_height=120):
    """按原始宽高比缩放品牌 LOGO，供 Flutter 首页 loadLogo() 使用。"""
    Image = _require_pillow()
    ratio = min(
        max_width / max(1, image.width),
        max_height / max(1, image.height),
    )
    width = max(1, int(round(image.width * ratio)))
    height = max(1, int(round(image.height * ratio)))
    return (
        image.convert("RGBa")
        .resize((width, height), _resize_filter(Image))
        .convert("RGBA")
    )


def _silhouette(image, size, inner=0.86):
    """Android 通知栏小图标：白色剪影 + 透明度遮罩。

    优先用饱和度提取彩色图形主体，避免深色圆角背景或白色外角被一起画进通知栏；
    灰度 LOGO 没有明显饱和度时退回亮度阈值。
    """
    Image = _require_pillow()
    from PIL import ImageChops

    base = _fit_square(image, size, inner)
    alpha = base.getchannel("A")
    saturation = base.convert("HSV").getchannel("S")
    if saturation.getextrema()[1] >= 40:
        mask = Image.eval(
            saturation,
            lambda value: 0
            if value < 40
            else min(255, int((value - 40) * 255 / 135)),
        )
    else:
        luminance = base.convert("L")
        mask = Image.eval(
            luminance,
            lambda value: 0
            if value < 80
            else min(255, int((value - 80) * 255 / 175)),
        )
    mask = ImageChops.multiply(alpha, mask)
    solid = Image.new("RGBA", (size, size), (255, 255, 255, 255))
    solid.putalpha(mask)
    return solid


def _save_png(image, path):
    path.parent.mkdir(parents=True, exist_ok=True)
    image.save(str(path), format="PNG", optimize=True)


def _save_ico(image, path, sizes):
    path.parent.mkdir(parents=True, exist_ok=True)
    canvas = _fit_square(image, max(sizes))
    canvas.save(str(path), format="ICO", sizes=[(s, s) for s in sizes])


def apply_logo(root, data, filename="", sciter=False):
    """把上传的 LOGO 生成各平台所需图标并写入源码树。

    同时生成 Flutter 界面左上角的 flutter/assets/icon.png 与首页 logo 资源，
    避免只换 exe 图标、界面内仍显示上游图标。
    sciter=True 时同时替换 src/ui.rs 中 Sciter 主窗口/页内图标的 base64 PNG，
    否则 Sciter 精简版仍会显示上游图标。
    返回 {"files": [...], "skipped": [...], "warnings": [...]}，
    源图最大边不足 1024px 时会提示放大生成的目标（如 res/icon.png 1024px）。
    """
    root = Path(root)
    image, source_format = _open_logo(data)
    info = {
        "format": source_format,
        "width": image.width,
        "height": image.height,
        "files": [],
        "skipped": [],
        "warnings": [],
    }
    if max(image.width, image.height) < 1024:
        info["warnings"].append(
            "源图最大边为 %dpx，1024px（Linux）与 432px（Android 自适应图标）"
            "为放大生成，可能偏软；建议上传 1024px 以上的 PNG。"
            % max(image.width, image.height)
        )

    def emit(relative, writer):
        path = root / relative
        if not path.parent.is_dir():
            info["skipped"].append(relative)
            return
        writer(path)
        info["files"].append(relative)

    # Windows：exe、MSI、便携版与任务栏图标
    for relative in (
        "flutter/windows/runner/resources/app_icon.ico",
        "res/icon.ico",
    ):
        emit(relative, lambda path: _save_ico(image, path, WINDOWS_ICO_SIZES))
    emit("res/tray-icon.ico", lambda path: _save_ico(image, path, (16, 24, 32, 48)))

    # Linux：桌面菜单、deb/rpm 包与托盘使用的 PNG
    for relative, size in LINUX_PNG_SIZES:
        emit(
            relative,
            lambda path, size=size: _save_png(_fit_square(image, size), path),
        )

    # Android：launcher、圆形图标、自适应前景与通知栏剪影
    for density, (launcher, foreground, stat) in ANDROID_MIPMAP_SIZES.items():
        base = "flutter/android/app/src/main/res/mipmap-%s" % density
        emit(
            base + "/ic_launcher.png",
            lambda path, size=launcher: _save_png(_fit_square(image, size), path),
        )
        emit(
            base + "/ic_launcher_round.png",
            lambda path, size=launcher: _save_png(_fit_square(image, size), path),
        )
        emit(
            base + "/ic_launcher_foreground.png",
            lambda path, size=foreground: _save_png(
                _fit_square(image, size, inner=0.72), path
            ),
        )
        emit(
            base + "/ic_stat_logo.png",
            lambda path, size=stat: _save_png(_silhouette(image, size), path),
        )

    # Flutter 界面内品牌：标题栏左上角 loadIcon() 与首页 loadLogo()
    emit(
        "flutter/assets/icon.png",
        lambda path: _save_png(_fit_square(image, 512), path),
    )
    logo_image = _fit_logo(image)
    for name in ("logo.png", "logo_light.png", "logo_dark.png"):
        emit(
            "flutter/assets/" + name,
            lambda path, logo=logo_image: _save_png(logo, path),
        )

    # Sciter 精简版：src/ui.rs 内嵌的 128x128 PNG data URI（窗口与页内图标）
    if sciter:
        ui_rs = root / "src" / "ui.rs"
        if not ui_rs.is_file():
            info["skipped"].append("src/ui.rs (Sciter LOGO)")
        else:
            buffer = io.BytesIO()
            _fit_square(image, 128).save(buffer, format="PNG", optimize=True)
            data_uri = "data:image/png;base64," + base64.b64encode(
                buffer.getvalue()
            ).decode("ascii")
            text = _read_text(ui_rs)
            # 只替换 get_icon() 内的图标常量，避免误改 ui.rs 里二维码等
            # 其它 data URI（例如 format!("data:image/png;base64,{s}")）。
            marker = "pub fn get_icon() -> String {"
            marker_at = text.find(marker)
            body_start = marker_at + len(marker) if marker_at >= 0 else -1
            body_end = text.find("\n}\n", body_start) if body_start >= 0 else -1
            if body_start < 0 or body_end < 0:
                info["skipped"].append("src/ui.rs (Sciter LOGO)")
            else:
                body = text[body_start:body_end]
                if data_uri in body:
                    info["files"].append("src/ui.rs (Sciter LOGO)")
                else:
                    new_body, count = re.subn(
                        r'"data:image/png;base64,[^"]*"',
                        lambda _match: '"%s"' % data_uri,
                        body,
                    )
                    if count:
                        _write_text(
                            ui_rs,
                            text[:body_start] + new_body + text[body_end:],
                        )
                        info["files"].append("src/ui.rs (Sciter LOGO)")
                    else:
                        info["skipped"].append("src/ui.rs (Sciter LOGO)")

    return info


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


def verify_logo_assets(root):
    """确认 Flutter 标题栏左上角图标资源确实生成，返回 (evidence, errors)。"""
    root = Path(root)
    evidence = []
    errors = []
    assets = (
        "flutter/assets/icon.png",
        "flutter/assets/logo.png",
        "flutter/assets/logo_light.png",
        "flutter/assets/logo_dark.png",
    )
    for rel in assets:
        path = root / rel
        if not path.is_file() or path.stat().st_size <= 0:
            errors.append("LOGO 资源缺失或为空：%s" % rel)
            continue
        digest = hashlib.sha256(path.read_bytes()).hexdigest()[:16]
        evidence.append(
            "LOGO 资源已生成：%s size=%d sha256=%s"
            % (rel, path.stat().st_size, digest)
        )
    pubspec = root / "flutter" / "pubspec.yaml"
    if pubspec.is_file():
        text = pubspec.read_text(encoding="utf-8", errors="replace")
        if "assets/" not in text:
            errors.append("flutter/pubspec.yaml 未声明 assets/，界面图标不会被打进产物")
        else:
            evidence.append("flutter/pubspec.yaml 已声明 assets/，界面图标会进入资源包")
    else:
        errors.append("缺少 flutter/pubspec.yaml，无法确认界面图标资源清单")
    return evidence, errors


def verify_requested(root, cfg):
    """检查请求的深度隐藏项是否真的落到源码，返回 (evidence, errors)。

    构建日志必须打印 evidence；errors 非空时应直接让构建失败，
    避免“开关勾了但产物没变”却继续出包。
    """
    root = Path(root)
    evidence = []
    errors = []

    def check(flag, rel_path, marker, label):
        if not bool(getattr(cfg, flag, False)):
            return
        path = root / rel_path
        if not path.is_file():
            errors.append("%s：缺少文件 %s" % (label, rel_path))
            return
        text = path.read_text(encoding="utf-8", errors="replace")
        if marker in text:
            evidence.append("%s：%s 已包含 %s" % (label, rel_path, marker))
        else:
            errors.append("%s：%s 未包含 %s" % (label, rel_path, marker))

    is_sciter = bool(getattr(cfg, "sciter", False))
    if is_sciter:
        check(
            "hide_service_start",
            "src/ui/index.tis",
            "hide_service_start",
            "隐藏服务启动按钮 (Sciter)",
        )
    else:
        check(
            "hide_service_start",
            "flutter/lib/desktop/pages/desktop_setting_page.dart",
            "hide-service-start",
            "隐藏服务启动按钮 (设置页)",
        )
        check(
            "hide_service_start",
            "flutter/lib/desktop/pages/connection_page.dart",
            "hide-service-start",
            "隐藏服务启动按钮 (首页)",
        )
        check(
            "hide_unlock_security",
            "flutter/lib/desktop/pages/desktop_setting_page.dart",
            "hide-unlock-security",
            "隐藏解锁安全设置按钮",
        )
        check(
            "hide_unlock_network",
            "flutter/lib/desktop/pages/desktop_setting_page.dart",
            "hide-unlock-network",
            "隐藏解锁网络设置按钮",
        )
    return evidence, errors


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
    hide_cm_patches = _hide_cm_patches(cfg)
    if hide_cm_patches:
        hide_cm_path = root / "libs" / "hbb_common" / "src" / "password_security.rs"
        if hide_cm_path.is_file():
            all_results += [
                (str(hide_cm_path), name, status)
                for name, status in _apply_file(hide_cm_path, hide_cm_patches, check_only)
            ]
        else:
            all_results.append(
                (str(hide_cm_path), "连接管理窗口隐藏开关", "缺少文件，跳过")
            )
    all_results += [
        (str(common_path), name, status)
        for name, status in _apply_file(common_path, _common_patches(cfg), check_only)
    ]
    all_results += [
        (str(updater_path), name, status)
        for name, status in _apply_file(updater_path, _updater_patches(cfg), check_only)
    ]

    # 品牌统一替换：Rust 翻译兜底与 Windows 原生弹窗标题（1.5.x 文件缺失时跳过）
    for rel, patches, label in (
        ("src/lang.rs", _lang_brand_patches(cfg), "翻译文案品牌替换"),
        ("src/platform/windows.rs", _windows_caption_patches(cfg), "原生弹窗标题"),
    ):
        if not patches:
            continue
        path = root / rel
        if not path.is_file():
            all_results.append((str(path), label, "缺少文件，跳过"))
            continue
        all_results += [
            (str(path), name, status)
            for name, status in _apply_file(path, patches, check_only)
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

    flutter_patches = _flutter_common_patches(cfg) + _flutter_ui_brand_patches(cfg)
    if flutter_patches:
        flutter_common_path = root / "flutter" / "lib" / "common.dart"
        if not flutter_common_path.is_file():
            raise PatchError("缺少源码文件：%s（用于窗口标题/品牌文案定制）" % flutter_common_path)
        all_results += [
            (str(flutter_common_path), name, status)
            for name, status in _apply_file(flutter_common_path, flutter_patches, check_only)
        ]

    settings_hide_patches = _flutter_settings_hide_patches(cfg)
    if settings_hide_patches:
        settings_path = root / "flutter" / "lib" / "desktop" / "pages" / "desktop_setting_page.dart"
        if settings_path.is_file():
            all_results += [
                (str(settings_path), name, status)
                for name, status in _apply_file(settings_path, settings_hide_patches, check_only)
            ]
        else:
            all_results.append(
                (str(settings_path), "设置页深度隐藏", "缺少文件，跳过")
            )

    connection_service_patches = _flutter_connection_service_patches(cfg)
    if connection_service_patches:
        connection_page_path = root / "flutter" / "lib" / "desktop" / "pages" / "connection_page.dart"
        if connection_page_path.is_file():
            all_results += [
                (str(connection_page_path), name, status)
                for name, status in _apply_file(
                    connection_page_path, connection_service_patches, check_only
                )
            ]
        else:
            all_results.append(
                (str(connection_page_path), "首页服务启动入口隐藏", "缺少文件，跳过")
            )

    ffi_service_patches = _flutter_ffi_service_patches(cfg)
    if ffi_service_patches:
        ffi_path = root / "src" / "flutter_ffi.rs"
        if ffi_path.is_file():
            all_results += [
                (str(ffi_path), name, status)
                for name, status in _apply_file(ffi_path, ffi_service_patches, check_only)
            ]
        else:
            all_results.append((str(ffi_path), "首次启动自动拉起服务", "缺少文件，跳过"))

    notify_patches = _flutter_service_autostart_notify_patches(cfg)
    if notify_patches:
        main_dart_path = root / "flutter" / "lib" / "main.dart"
        if main_dart_path.is_file():
            all_results += [
                (str(main_dart_path), name, status)
                for name, status in _apply_file(main_dart_path, notify_patches, check_only)
            ]
        else:
            all_results.append((str(main_dart_path), "服务自启失败提示", "缺少文件，跳过"))

    win_service_patches = _windows_service_autostart_patches(cfg)
    if win_service_patches:
        win_platform_path = root / "src" / "platform" / "windows.rs"
        if win_platform_path.is_file():
            all_results += [
                (str(win_platform_path), name, status)
                for name, status in _apply_file(
                    win_platform_path, win_service_patches, check_only
                )
            ]
        else:
            all_results.append(
                (str(win_platform_path), "Windows 服务自启注册", "缺少文件，跳过")
            )

    # 1.5.x 把网络设置移到了 mobile/widgets/dialog.dart；其他版本跳过而不阻断构建
    hide_path = root / "flutter" / "lib" / "mobile" / "widgets" / "dialog.dart"
    if hide_path.is_file():
        hide_text = _read_text(hide_path)
        hide_patches = _server_address_patches(cfg, hide_text)
        if hide_patches:
            all_results += [
                (str(hide_path), name, status)
                for name, status in _apply_file(hide_path, hide_patches, check_only)
            ]
        else:
            all_results.append(
                (str(hide_path), "网络设置隐藏服务器地址", "跳过（未找到 1.5.x 锚点）")
            )
    else:
        all_results.append(
            (str(hide_path), "网络设置隐藏服务器地址", "缺少文件，跳过（非 1.5.x 源码）")
        )

    platform_files = [
        ("flutter/windows/runner/Runner.rc", _windows_rc_patches(cfg)),
        ("flutter/windows/runner/main.cpp", _windows_main_patches(cfg)),
        ("flutter/android/app/src/main/AndroidManifest.xml", _android_manifest_patches(cfg)),
        ("flutter/android/app/src/main/res/values/strings.xml", _android_strings_patches(cfg)),
        (
            "flutter/android/app/src/main/kotlin/com/carriez/flutter_hbb/MainService.kt",
            _android_change_notification_patches(cfg),
        ),
        (
            "flutter/android/app/src/main/kotlin/com/carriez/flutter_hbb/BootReceiver.kt",
            _android_boot_toast_patches(cfg),
        ),
        ("flutter/lib/desktop/widgets/tabbar_widget.dart", _flutter_tabbar_patches(cfg)),
        ("flutter/linux/my_application.cc", _linux_title_patches(cfg)),
        ("res/rustdesk.desktop", _linux_desktop_entry_patches(cfg)),
        ("res/rustdesk-link.desktop", _linux_desktop_entry_patches(cfg)),
        ("res/rustdesk.service", _linux_service_patches(cfg)),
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

    msi_patches = _msi_wizard_patches(cfg)
    if msi_patches:
        msi_path = root / "res" / "msi" / "Package" / "Language" / "Package.en-us.wxl"
        if msi_path.is_file():
            all_results += [
                (str(msi_path), name, status)
                for name, status in _apply_file(msi_path, msi_patches, check_only)
            ]
        else:
            all_results.append((str(msi_path), "MSI 安装向导品牌替换", "缺少文件，跳过"))

    # Sciter（无 Flutter）精简版：标题、关于页、服务器地址与入口锚点
    if bool(getattr(cfg, "sciter", False)):
        for rel, patches in _sciter_patches(cfg):
            path = root / rel
            if not path.is_file():
                all_results.append((str(path), "Sciter 品牌补丁", "缺少文件，跳过"))
                continue
            all_results += [
                (str(path), name, status)
                for name, status in _apply_file(path, patches, check_only)
            ]
    if not check_only:
        evidence, errors = verify_requested(root, cfg)
        if errors:
            raise PatchError(
                "深度隐藏验证失败（不生成“假生效”产物）：\n  " + "\n  ".join(errors)
            )
        for line in evidence:
            all_results.append(("(深度隐藏验证)", line, "已验证"))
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
    parser.add_argument(
        "--no-replace-brand",
        dest="replace_brand",
        action="store_false",
        help="不启用 RustDesk 字样统一替换（默认启用）",
    )
    parser.set_defaults(replace_brand=True)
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
    parser.add_argument(
        "--hide-stop-service",
        action="store_true",
        help="深度隐藏：隐藏客户端与托盘中的停止服务按钮（默认显示）",
    )
    parser.add_argument(
        "--hide-tray",
        action="store_true",
        help="深度隐藏：隐藏系统托盘图标（默认显示）",
    )
    parser.add_argument(
        "--show-server-address",
        action="store_true",
        help="在客户端设置 → 网络中显示服务器地址（默认隐藏且禁止导出）",
    )
    parser.add_argument("--enable-check-update", action="store_true", help="保留更新检查（默认禁用）")
    parser.add_argument("--show-scam-warning", action="store_true", help="显示移动端防诈提示（默认隐藏）")
    parser.add_argument(
        "--sciter",
        action="store_true",
        help="按 Sciter（无 Flutter）精简版应用 src/ui 标题/关于页/入口锚点",
    )
    parser.add_argument(
        "--no-file-transfer",
        action="store_true",
        help="精简版隐藏文件传输入口（默认保留）",
    )
    parser.add_argument(
        "--no-port-forward",
        action="store_true",
        help="精简版隐藏端口转发入口（默认保留）",
    )
    parser.add_argument(
        "--show-feature-menus",
        dest="hide_feature_menus",
        action="store_false",
        help="Sciter 精简版显示功能权限菜单（默认隐藏）",
    )
    parser.set_defaults(hide_feature_menus=True)
    parser.add_argument("--check", action="store_true", help="只校验锚点，不写入文件")
    return parser


def main():
    cfg = make_parser().parse_args()
    cfg.hide_cm = not cfg.no_hide_cm
    cfg.hide_server_address = not cfg.show_server_address
    cfg.keep_file_transfer = not cfg.no_file_transfer
    cfg.keep_port_forward = not cfg.no_port_forward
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
