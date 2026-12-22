use std::{
    collections::HashMap,
    iter::FromIterator,
    sync::{Arc, Mutex},
};

use sciter::Value;

use hbb_common::{
    allow_err,
    config::{LocalConfig, PeerConfig},
    log,
};

#[cfg(not(feature = "flutter"))]
use crate::ui_session_interface::Session;
use crate::{common::get_app_name, ipc, ui_interface::*};

mod cm;
#[cfg(feature = "inline")]
pub mod inline;
pub mod remote;

#[allow(dead_code)]
type Status = (i32, bool, i64, String);

lazy_static::lazy_static! {
    // stupid workaround for https://sciter.com/forums/topic/crash-on-latest-tis-mac-sdk-sometimes/
    static ref STUPID_VALUES: Mutex<Vec<Arc<Vec<Value>>>> = Default::default();
}

#[cfg(not(feature = "flutter"))]
lazy_static::lazy_static! {
    pub static ref CUR_SESSION: Arc<Mutex<Option<Session<remote::SciterHandler>>>> = Default::default();
}

struct UIHostHandler;

pub fn start(args: &mut [String]) {
    #[cfg(target_os = "macos")]
    crate::platform::delegate::show_dock();
    #[cfg(all(target_os = "linux", feature = "inline"))]
    {
        let app_dir = std::env::var("APPDIR").unwrap_or("".to_string());
        let mut so_path = "/usr/share/rustdesk/libsciter-gtk.so".to_owned();
        for (prefix, dir) in [
            ("", "/usr"),
            ("", "/app"),
            (&app_dir, "/usr"),
            (&app_dir, "/app"),
        ]
        .iter()
        {
            let path = format!("{prefix}{dir}/share/rustdesk/libsciter-gtk.so");
            if std::path::Path::new(&path).exists() {
                so_path = path;
                break;
            }
        }
        sciter::set_library(&so_path).ok();
    }
    #[cfg(windows)]
    // Check if there is a sciter.dll nearby.
    if let Ok(exe) = std::env::current_exe() {
        if let Some(parent) = exe.parent() {
            let sciter_dll_path = parent.join("sciter.dll");
            if sciter_dll_path.exists() {
                // Try to set the sciter dll.
                let p = sciter_dll_path.to_string_lossy().to_string();
                log::debug!("Found dll:{}, \n {:?}", p, sciter::set_library(&p));
            }
        }
    }
    // https://github.com/c-smile/sciter-sdk/blob/master/include/sciter-x-types.h
    // https://github.com/rustdesk/rustdesk/issues/132#issuecomment-886069737
    #[cfg(windows)]
    allow_err!(sciter::set_options(sciter::RuntimeOptions::GfxLayer(
        sciter::GFX_LAYER::WARP
    )));
    use sciter::SCRIPT_RUNTIME_FEATURES::*;
    allow_err!(sciter::set_options(sciter::RuntimeOptions::ScriptFeatures(
        ALLOW_FILE_IO as u8 | ALLOW_SOCKET_IO as u8 | ALLOW_EVAL as u8 | ALLOW_SYSINFO as u8
    )));
    let mut frame = sciter::WindowBuilder::main_window().create();
    #[cfg(windows)]
    allow_err!(sciter::set_options(sciter::RuntimeOptions::UxTheming(true)));
    // Custom build: Sciter window title.
    {
        const CUSTOM_WINDOW_TITLE: &str = "VNN-Client";
        if CUSTOM_WINDOW_TITLE.is_empty() {
            frame.set_title(&crate::get_app_name());
        } else {
            frame.set_title(CUSTOM_WINDOW_TITLE);
        }
    }
    #[cfg(target_os = "macos")]
    crate::platform::delegate::make_menubar(frame.get_host(), args.is_empty());
    #[cfg(windows)]
    crate::platform::try_set_window_foreground(frame.get_hwnd() as _);
    let page;
    if args.len() > 1 && args[0] == "--play" {
        args[0] = "--connect".to_owned();
        let path: std::path::PathBuf = (&args[1]).into();
        let id = path
            .file_stem()
            .map(|p| p.to_str().unwrap_or(""))
            .unwrap_or("")
            .to_owned();
        args[1] = id;
    }
    if args.is_empty() {
        std::thread::spawn(move || check_zombie());
        crate::common::check_software_update();
        frame.event_handler(UI {});
        frame.sciter_handler(UIHostHandler {});
        page = "index.html";
        // Start pulse audio local server.
        #[cfg(target_os = "linux")]
        std::thread::spawn(crate::ipc::start_pa);
    } else if args[0] == "--install" {
        frame.event_handler(UI {});
        frame.sciter_handler(UIHostHandler {});
        page = "install.html";
    } else if args[0] == "--cm" {
        frame.register_behavior("connection-manager", move || {
            Box::new(cm::SciterConnectionManager::new())
        });
        page = "cm.html";
        *cm::HIDE_CM.lock().unwrap() = crate::ipc::get_config("hide_cm")
            .ok()
            .flatten()
            .unwrap_or_default()
            == "true";
    } else if (args[0] == "--connect"
        || args[0] == "--file-transfer"
        || args[0] == "--port-forward"
        || args[0] == "--rdp")
        && args.len() > 1
    {
        #[cfg(windows)]
        {
            let hw = frame.get_host().get_hwnd();
            crate::platform::windows::enable_lowlevel_keyboard(hw as _);
        }
        let mut iter = args.iter();
        let Some(cmd) = iter.next() else {
            log::error!("Failed to get cmd arg");
            return;
        };
        let cmd = cmd.to_owned();
        let Some(id) = iter.next() else {
            log::error!("Failed to get id arg");
            return;
        };
        let id = id.to_owned();
        let pass = iter.next().unwrap_or(&"".to_owned()).clone();
        let args: Vec<String> = iter.map(|x| x.clone()).collect();
        frame.set_title(&id);
        frame.register_behavior("native-remote", move || {
            let handler =
                remote::SciterSession::new(cmd.clone(), id.clone(), pass.clone(), args.clone());
            #[cfg(not(feature = "flutter"))]
            {
                *CUR_SESSION.lock().unwrap() = Some(handler.inner());
            }
            Box::new(handler)
        });
        page = "remote.html";
    } else {
        log::error!("Wrong command: {:?}", args);
        return;
    }
    #[cfg(feature = "inline")]
    {
        let html = if page == "index.html" {
            inline::get_index()
        } else if page == "cm.html" {
            inline::get_cm()
        } else if page == "install.html" {
            inline::get_install()
        } else {
            inline::get_remote()
        };
        frame.load_html(html.as_bytes(), Some(page));
    }
    #[cfg(not(feature = "inline"))]
    frame.load_file(&format!(
        "file://{}/src/ui/{}",
        std::env::current_dir()
            .map(|c| c.display().to_string())
            .unwrap_or("".to_owned()),
        page
    ));
    let hide_cm = *cm::HIDE_CM.lock().unwrap();
    if !args.is_empty() && args[0] == "--cm" && hide_cm {
        // run_app calls expand(show) + run_loop, we use collapse(hide) + run_loop instead to create a hidden window
        frame.collapse(true);
        frame.run_loop();
        return;
    }
    frame.run_app();
}

struct UI {}

impl UI {
    fn recent_sessions_updated(&self) -> bool {
        recent_sessions_updated()
    }

    fn get_id(&self) -> String {
        ipc::get_id()
    }

    fn temporary_password(&mut self) -> String {
        temporary_password()
    }

    fn update_temporary_password(&self) {
        update_temporary_password()
    }

    fn set_permanent_password(&self, password: String) {
        let _ = set_permanent_password_with_result(password);
    }

    fn is_local_permanent_password_set(&self) -> bool {
        is_local_permanent_password_set()
    }

    fn is_permanent_password_set(&self) -> bool {
        is_permanent_password_set()
    }

    fn get_remote_id(&mut self) -> String {
        LocalConfig::get_remote_id()
    }

    fn set_remote_id(&mut self, id: String) {
        LocalConfig::set_remote_id(&id);
    }

    fn goto_install(&mut self) {
        goto_install();
    }

    fn install_me(&mut self, _options: String, _path: String) {
        install_me(_options, _path, false, false);
    }

    fn update_me(&self, _path: String) {
        update_me(_path);
    }

    fn run_without_install(&self) {
        run_without_install();
    }

    fn show_run_without_install(&self) -> bool {
        show_run_without_install()
    }

    fn get_license(&self) -> String {
        get_license()
    }

    fn get_option(&self, key: String) -> String {
        get_option(key)
    }

    fn get_local_option(&self, key: String) -> String {
        get_local_option(key)
    }

    fn set_local_option(&self, key: String, value: String) {
        set_local_option(key, value);
    }

    fn peer_has_password(&self, id: String) -> bool {
        peer_has_password(id)
    }

    fn forget_password(&self, id: String) {
        forget_password(id)
    }

    fn get_peer_option(&self, id: String, name: String) -> String {
        get_peer_option(id, name)
    }

    fn set_peer_option(&self, id: String, name: String, value: String) {
        set_peer_option(id, name, value)
    }

    fn using_public_server(&self) -> bool {
        crate::using_public_server()
    }

    fn is_incoming_only(&self) -> bool {
        hbb_common::config::is_incoming_only()
    }

    pub fn is_outgoing_only(&self) -> bool {
        hbb_common::config::is_outgoing_only()
    }

    pub fn is_custom_client(&self) -> bool {
        crate::common::is_custom_client()
    }

    pub fn is_disable_settings(&self) -> bool {
        hbb_common::config::is_disable_settings()
    }

    pub fn is_disable_account(&self) -> bool {
        hbb_common::config::is_disable_account()
    }

    pub fn is_disable_installation(&self) -> bool {
        hbb_common::config::is_disable_installation()
    }

    pub fn is_disable_ab(&self) -> bool {
        hbb_common::config::is_disable_ab()
    }

    fn get_options(&self) -> Value {
        let hashmap: HashMap<String, String> =
            serde_json::from_str(&get_options()).unwrap_or_default();
        let mut m = Value::map();
        for (k, v) in hashmap {
            m.set_item(k, v);
        }
        m
    }

    fn test_if_valid_server(&self, host: String, test_with_proxy: bool) -> String {
        test_if_valid_server(host, test_with_proxy)
    }

    fn get_sound_inputs(&self) -> Value {
        Value::from_iter(get_sound_inputs())
    }

    fn set_options(&self, v: Value) {
        let mut m = HashMap::new();
        for (k, v) in v.items() {
            if let Some(k) = k.as_string() {
                if let Some(v) = v.as_string() {
                    if !v.is_empty() {
                        m.insert(k, v);
                    }
                }
            }
        }
        set_options(m);
    }

    fn set_option(&self, key: String, value: String) {
        set_option(key, value);
    }

    fn install_path(&mut self) -> String {
        install_path()
    }

    fn install_options(&self) -> String {
        install_options()
    }

    fn get_socks(&self) -> Value {
        Value::from_iter(get_socks())
    }

    fn set_socks(&self, proxy: String, username: String, password: String) {
        set_socks(proxy, username, password)
    }

    fn is_installed(&self) -> bool {
        is_installed()
    }

    fn get_supported_privacy_mode_impls(&self) -> String {
        serde_json::to_string(&crate::privacy_mode::get_supported_privacy_mode_impl())
            .unwrap_or_default()
    }

    fn is_root(&self) -> bool {
        is_root()
    }

    fn is_release(&self) -> bool {
        #[cfg(not(debug_assertions))]
        return true;
        #[cfg(debug_assertions)]
        return false;
    }

    fn is_share_rdp(&self) -> bool {
        is_share_rdp()
    }

    fn set_share_rdp(&self, _enable: bool) {
        set_share_rdp(_enable);
    }

    fn is_installed_lower_version(&self) -> bool {
        is_installed_lower_version()
    }

    fn closing(&mut self, x: i32, y: i32, w: i32, h: i32) {
        crate::server::input_service::fix_key_down_timeout_at_exit();
        LocalConfig::set_size(x, y, w, h);
    }

    fn get_size(&mut self) -> Value {
        let s = LocalConfig::get_size();
        let mut v = Vec::new();
        v.push(s.0);
        v.push(s.1);
        v.push(s.2);
        v.push(s.3);
        Value::from_iter(v)
    }

    fn get_mouse_time(&self) -> f64 {
        get_mouse_time()
    }

    fn check_mouse_time(&self) {
        check_mouse_time()
    }

    fn get_connect_status(&mut self) -> Value {
        let mut v = Value::array(0);
        let x = get_connect_status();
        v.push(x.status_num);
        v.push(x.key_confirmed);
        v.push(x.id);
        v
    }

    #[inline]
    fn get_peer_value(id: String, p: PeerConfig) -> Value {
        let values = vec![
            id,
            p.info.username.clone(),
            p.info.hostname.clone(),
            p.info.platform.clone(),
            p.options.get("alias").unwrap_or(&"".to_owned()).to_owned(),
        ];
        Value::from_iter(values)
    }

    fn get_peer(&self, id: String) -> Value {
        let c = get_peer(id.clone());
        Self::get_peer_value(id, c)
    }

    fn get_fav(&self) -> Value {
        Value::from_iter(get_fav())
    }

    fn store_fav(&self, fav: Value) {
        let mut tmp = vec![];
        fav.values().for_each(|v| {
            if let Some(v) = v.as_string() {
                if !v.is_empty() {
                    tmp.push(v);
                }
            }
        });
        store_fav(tmp);
    }

    fn get_recent_sessions(&mut self) -> Value {
        // to-do: limit number of recent sessions, and remove old peer file
        let peers: Vec<Value> = PeerConfig::peers(None)
            .drain(..)
            .map(|p| Self::get_peer_value(p.0, p.2))
            .collect();
        Value::from_iter(peers)
    }

    fn get_icon(&mut self) -> String {
        get_icon()
    }

    fn remove_peer(&mut self, id: String) {
        PeerConfig::remove(&id);
    }

    fn remove_discovered(&mut self, id: String) {
        remove_discovered(id);
    }

    fn send_wol(&mut self, id: String) {
        crate::lan::send_wol(id)
    }

    fn new_remote(&mut self, id: String, remote_type: String, force_relay: bool) {
        new_remote(id, remote_type, force_relay)
    }

    fn is_process_trusted(&mut self, _prompt: bool) -> bool {
        is_process_trusted(_prompt)
    }

    fn is_can_screen_recording(&mut self, _prompt: bool) -> bool {
        is_can_screen_recording(_prompt)
    }

    fn is_installed_daemon(&mut self, _prompt: bool) -> bool {
        is_installed_daemon(_prompt)
    }

    fn get_error(&mut self) -> String {
        get_error()
    }

    fn is_login_wayland(&mut self) -> bool {
        is_login_wayland()
    }

    fn current_is_wayland(&mut self) -> bool {
        current_is_wayland()
    }

    fn get_software_update_url(&self) -> String {
        crate::SOFTWARE_UPDATE_URL.lock().unwrap().clone()
    }

    fn get_new_version(&self) -> String {
        get_new_version()
    }

    fn get_version(&self) -> String {
        get_version()
    }

    fn get_fingerprint(&self) -> String {
        get_fingerprint()
    }

    fn get_app_name(&self) -> String {
        get_app_name()
    }

    fn get_software_ext(&self) -> String {
        #[cfg(windows)]
        let p = "exe";
        #[cfg(target_os = "macos")]
        let p = "dmg";
        #[cfg(target_os = "linux")]
        let p = "deb";
        p.to_owned()
    }

    fn get_software_store_path(&self) -> String {
        let mut p = std::env::temp_dir();
        let name = crate::SOFTWARE_UPDATE_URL
            .lock()
            .unwrap()
            .split("/")
            .last()
            .map(|x| x.to_owned())
            .unwrap_or(crate::get_app_name());
        p.push(name);
        format!("{}.{}", p.to_string_lossy(), self.get_software_ext())
    }

    fn create_shortcut(&self, _id: String) {
        #[cfg(windows)]
        create_shortcut(_id)
    }

    fn discover(&self) {
        std::thread::spawn(move || {
            allow_err!(crate::lan::discover());
        });
    }

    fn get_lan_peers(&self) -> String {
        // let peers = get_lan_peers()
        //     .into_iter()
        //     .map(|mut peer| {
        //         (
        //             peer.remove("id").unwrap_or_default(),
        //             peer.remove("username").unwrap_or_default(),
        //             peer.remove("hostname").unwrap_or_default(),
        //             peer.remove("platform").unwrap_or_default(),
        //         )
        //     })
        //     .collect::<Vec<(String, String, String, String)>>();
        serde_json::to_string(&get_lan_peers()).unwrap_or_default()
    }

    fn get_uuid(&self) -> String {
        get_uuid()
    }

    fn open_url(&self, url: String) {
        #[cfg(windows)]
        let p = "explorer";
        #[cfg(target_os = "macos")]
        let p = "open";
        #[cfg(target_os = "linux")]
        let p = if std::path::Path::new("/usr/bin/firefox").exists() {
            "firefox"
        } else {
            "xdg-open"
        };
        allow_err!(std::process::Command::new(p).arg(url).spawn());
    }

    fn change_id(&self, id: String) {
        reset_async_job_status();
        let old_id = self.get_id();
        change_id_shared(id, old_id);
    }

    fn http_request(&self, url: String, method: String, body: Option<String>, header: String) {
        http_request(url, method, body, header)
    }

    fn post_request(&self, url: String, body: String, header: String) {
        post_request(url, body, header)
    }

    fn is_ok_change_id(&self) -> bool {
        hbb_common::machine_uid::get().is_ok()
    }

    fn get_async_job_status(&self) -> String {
        get_async_job_status()
    }

    fn get_http_status(&self, url: String) -> Option<String> {
        get_async_http_status(url)
    }

    fn t(&self, name: String) -> String {
        crate::client::translate(name)
    }

    fn is_xfce(&self) -> bool {
        crate::platform::is_xfce()
    }

    fn get_api_server(&self) -> String {
        get_api_server()
    }

    fn has_hwcodec(&self) -> bool {
        has_hwcodec()
    }

    fn has_vram(&self) -> bool {
        has_vram()
    }

    fn get_langs(&self) -> String {
        get_langs()
    }

    fn video_save_directory(&self, root: bool) -> String {
        video_save_directory(root)
    }

    fn handle_relay_id(&self, id: String) -> String {
        handle_relay_id(&id).to_owned()
    }

    fn get_login_device_info(&self) -> String {
        get_login_device_info_json()
    }

    fn support_remove_wallpaper(&self) -> bool {
        support_remove_wallpaper()
    }

    fn has_valid_2fa(&self) -> bool {
        has_valid_2fa()
    }

    fn generate2fa(&self) -> String {
        generate2fa()
    }

    pub fn verify2fa(&self, code: String) -> bool {
        verify2fa(code)
    }

    fn verify_login(&self, raw: String, id: String) -> bool {
        crate::verify_login(&raw, &id)
    }

    fn generate_2fa_img_src(&self, data: String) -> String {
        let v = qrcode_generator::to_png_to_vec(data, qrcode_generator::QrCodeEcc::Low, 128)
            .unwrap_or_default();
        let s = hbb_common::sodiumoxide::base64::encode(
            v,
            hbb_common::sodiumoxide::base64::Variant::Original,
        );
        format!("data:image/png;base64,{s}")
    }

    pub fn check_hwcodec(&self) {
        check_hwcodec()
    }

    fn is_option_fixed(&self, key: String) -> bool {
        crate::ui_interface::is_option_fixed(&key)
    }

    fn get_builtin_option(&self, key: String) -> String {
        crate::ui_interface::get_builtin_option(&key)
    }

    fn is_remote_modify_enabled_by_control_permissions(&self) -> String {
        match crate::ui_interface::is_remote_modify_enabled_by_control_permissions() {
            Some(true) => "true",
            Some(false) => "false",
            None => "",
        }
        .to_string()
    }
}

impl sciter::EventHandler for UI {
    sciter::dispatch_script_call! {
        fn t(String);
        fn get_api_server();
        fn is_xfce();
        fn using_public_server();
        fn is_custom_client();
        fn is_outgoing_only();
        fn is_incoming_only();
        fn is_disable_settings();
        fn is_disable_account();
        fn is_disable_installation();
        fn is_disable_ab();
        fn get_id();
        fn temporary_password();
        fn update_temporary_password();
        fn set_permanent_password(String);
        fn is_local_permanent_password_set();
        fn is_permanent_password_set();
        fn get_remote_id();
        fn set_remote_id(String);
        fn closing(i32, i32, i32, i32);
        fn get_size();
        fn new_remote(String, String, bool);
        fn send_wol(String);
        fn remove_peer(String);
        fn remove_discovered(String);
        fn get_connect_status();
        fn get_mouse_time();
        fn check_mouse_time();
        fn get_recent_sessions();
        fn get_peer(String);
        fn get_fav();
        fn store_fav(Value);
        fn recent_sessions_updated();
        fn get_icon();
        fn install_me(String, String);
        fn is_installed();
        fn get_supported_privacy_mode_impls();
        fn is_root();
        fn is_release();
        fn set_socks(String, String, String);
        fn get_socks();
        fn is_share_rdp();
        fn set_share_rdp(bool);
        fn is_installed_lower_version();
        fn install_path();
        fn install_options();
        fn goto_install();
        fn is_process_trusted(bool);
        fn is_can_screen_recording(bool);
        fn is_installed_daemon(bool);
        fn get_error();
        fn is_login_wayland();
        fn current_is_wayland();
        fn get_options();
        fn get_option(String);
        fn get_local_option(String);
        fn set_local_option(String, String);
        fn get_peer_option(String, String);
        fn peer_has_password(String);
        fn forget_password(String);
        fn set_peer_option(String, String, String);
        fn get_license();
        fn test_if_valid_server(String, bool);
        fn get_sound_inputs();
        fn set_options(Value);
        fn set_option(String, String);
        fn get_software_update_url();
        fn get_new_version();
        fn get_version();
        fn get_fingerprint();
        fn update_me(String);
        fn show_run_without_install();
        fn run_without_install();
        fn get_app_name();
        fn get_software_store_path();
        fn get_software_ext();
        fn open_url(String);
        fn change_id(String);
        fn get_async_job_status();
        fn post_request(String, String, String);
        fn is_ok_change_id();
        fn create_shortcut(String);
        fn discover();
        fn get_lan_peers();
        fn get_uuid();
        fn has_hwcodec();
        fn has_vram();
        fn get_langs();
        fn video_save_directory(bool);
        fn handle_relay_id(String);
        fn get_login_device_info();
        fn support_remove_wallpaper();
        fn has_valid_2fa();
        fn generate2fa();
        fn generate_2fa_img_src(String);
        fn verify2fa(String);
        fn check_hwcodec();
        fn verify_login(String, String);
        fn is_option_fixed(String);
        fn get_builtin_option(String);
        fn is_remote_modify_enabled_by_control_permissions();
    }
}

impl sciter::host::HostHandler for UIHostHandler {
    fn on_graphics_critical_failure(&mut self) {
        log::error!("Critical rendering error: e.g. DirectX gfx driver error. Most probably bad gfx drivers.");
    }
}

#[cfg(not(target_os = "linux"))]
fn get_sound_inputs() -> Vec<String> {
    let mut out = Vec::new();
    use cpal::traits::{DeviceTrait, HostTrait};
    let host = cpal::default_host();
    if let Ok(devices) = host.devices() {
        for device in devices {
            if device.default_input_config().is_err() {
                continue;
            }
            if let Ok(name) = device.name() {
                out.push(name);
            }
        }
    }
    out
}

#[cfg(target_os = "linux")]
fn get_sound_inputs() -> Vec<String> {
    crate::platform::linux::get_pa_sources()
        .drain(..)
        .map(|x| x.1)
        .collect()
}

// sacrifice some memory
pub fn value_crash_workaround(values: &[Value]) -> Arc<Vec<Value>> {
    let persist = Arc::new(values.to_vec());
    STUPID_VALUES.lock().unwrap().push(persist.clone());
    persist
}

pub fn get_icon() -> String {
    // 128x128
    #[cfg(target_os = "macos")]
    // 128x128 on 160x160 canvas, then shrink to 128, mac looks better with padding
    {
        "data:image/png;base64,iVBORw0KGgoAAAANSUhEUgAAAIAAAACACAYAAADDPmHLAABC6klEQVR42u29e5Sc1XUn+tvnfF999eynulsvBAIhAQLE27xsgz3YGRw7icci686dxJmblZmVxLn3rjzWXV5ZjtAkM+OVx70rcTwJeGwDNn4gwMYijGNs87YAI4xAwkIIvdXqh/pZ1VXf65x9/zjnfN9XLbxm1iCQYFSsorpa3dVV39ln79/+7d/eBzhzO3M7cztzO3P7X/RG/yt+aGY+4XMTEQDwGZN47y66eOyxx7z/3s/cd9998s0M5L16897rH/C+++6Tt912myIiDUADwD333FPr6ekRzWYzW+iVK1e2iSgt/t7GjRs1Eb2nvcJ71tI3bdokNm/ezM6tP/jgg9ckSXIrEd1ARJcSUQCAmBnMrJRSB5n5J0qpx5rN5o9+7/d+b6ZgQPq9Gh7ovbzrAeC73/3uJwD8n8x8c71eF0IIKKVARC7ug5lBRGBmNJtNhGG4Ryn1Ta31Vz796U8fKhiUPmMApzm427Jli7jtttvUli1brvJ9/z+WSqWPBEGAJEkAIJVSku95QhCBATABaZoiTVLzlEgIISiOY8zOzo7Gcfz/joyM/P2tt94aMbOwoeQ9cxPvJZdPRHzbbbepBx544A/K5fITPT09HxFCaKWUqlWrvGTJEq+nt1fKoEwcBCT9gEpUop5aD40Mj4iBwQEpPUlxHHMQBGp4eHj54ODgXx8/fvzhO++8cz0R6U2bNon30sZ5T3wQ5/K/+tWvlvv7+/++Vqv9tovt1WpVNhoNzDbnMTkxCQpD1JIQ1TjBVI1wVHTgRxIlrmBoYClWrFgBryQxMTmBJE50qVTiNE3lxMTEoTiO/+/f/u3f/s57KSS8qw2g6PLvv//+86WU9/T3918bx7EiIjE0NETNhQUcOnAAvSrFeWUPg1EHfthGabaFbcs0dqzyUUsFVALEUxpqBljedxY2bNiAKI5w7NgxBEGgtNby+PHjnWaz+R/6+/v/6rbbblNFrHHGAE4t0Ps1z/O+2Gg0loVhqIIgkMPDw9j92mtIZqZx7dIBDC20EY4fQ6c5jzgKEYQK21YAL6yUqKQMr1RCpVpBNaiiNdpBeDjFDVfchFWrz8Lrr78OAFpKKWZnZzEzM/NAFEV/9JnPfObgpk2bxO23387v1nSR3qU7XxKReuSRR4IkSf4iCII/tkBPNRoN2dPTg+0vvoizAh/X9TcQHTqA1vQ0OIkBlUKlCUqhwrazgGdXAEGsoZkBJvjSR19/HwJRxtGXJnDx8itx/fXXYf+BfWi1FjgIAkRRROPj4zvb7fb/85nPfOYRANi4caPcsmWLOmMAb/Oud+TMli1bLg+C4O97e3uvT9NUK6UwPDwkUqXx4k9/iuvOWYkLBWN6717oOAQnMThJAJUgSRKUOzGeWknYtgoIohTK7V9NECRQLdcw0N+P8VenMYJV+JcfvRXTs9MYGxvjSqWiLS5oz8/P/83ExMRfb968eZ6Zhc0k3jXeQLxLdjwVGD3eunXrH9VqtSf7+vqud/H+rJUrxcTkcezcvh2/vH4t1ukY0/vfALEGgUEABAFgDdIKSFJoFUNxAsUxUo6gOIZCjFRFaC7MYfTYKPrPr2O25xi+fv89EJA4//zzKY5jSUR66dKl1RUrVnxu+fLlD//lX/7lDUSkiYg3btwo3y0GcNq/0ccee8xbvXq13rJlCz/44IPX/NZv/dY9jUbj30spS0mSqEa9LgeXLMGOl3dANefwq5etR2ViDAuTkxDgzACgNVilQJpApym8KMHBXoWDfYBIUyhOoVmBicEMMGukSmGh1UZ9oIKgX+Kn27aj4fdh/cXr0Ww1KQojrlar3Gg0ztFaf+pDH/pQ7bLLLnv5zjvvXLD1BPHEE0/wmRDwFkHe3/7t3/asXbv2s77v/1Fvb68fhqFK01QMDQ1Ra2EBO372M2w4ewWuWbYUrYP7kC60QKkCpzGgEnCcQIchdGTuSRwiaEV44mzGU+cApShFwgpaKwAEAQmCABRBaAEiiZ56A309/Zh8dQ5nVdfgwx+6Bc2FeRwbPYZSqaQBiFarhbGxsRdmZ2f/w2c/+9mtLl0EgNM1ZaTTceGLRZitW7f+ZqPR+NOBgYG1SZIgTVMVBIGsVKt49dVXMTcxgVuuugzLSWP+yCEgTs2ipymQxtBxDI4icNiBjiOoKEIahyi1IjyxSuPp1UApTBBzCqVSaGYQJAQIYAFSAgQJYoFKuYKhJUuwMB6DR318+MZfwrIVy3DgwH5EUcRBEHCapmJsbCydnZ29v91u/+VnP/vZn7nPtWvXLj7dDOG0MADnLokoQ9GPPPLIrT09PZ/t6em5sVQqodPpKAJET28vTR4/jpdfegmrR4Zw08UXgqePozM1BaEVOEnASgFpDI5jcBxCh6F5jCLoKESaxvCbIZ5cxXj6HMCPYiRpgkTZMKAJBAKYQFqAIEAsQPDgSx8DAwMoIcDMngWsG7oEN974fjQXmhgbG4OUUkspRRiGGB0dnZqbm7ur0+l88XOf+9z+09EjnEoDoE2bNtHtt99OhYWnRx555JZ6vf5/9fX13dpoNBCGoVYqRa1aE4lS2PHSS2jNzODmq6/A2QO96IwdhQ5DUGpjvFJAEoPjCDqKwHFovg7tYxwiiWMErQhPrtJ45hyCH0aIdIzEpoja1v5YIwsJgiWgCQQJSR7qtTr6+/vROhpCTtdw45UfwKrVqzA+Po7Z2VkOgoABiGaziYmJiaNzc3NfXVhY+PLmzZsPFEmsU11yplOx6DfddJO4+eabi7X33kaj8Yl6vf47/f397+/v70e73WalFFfKZSE9D7tfew1vvP46Ll59Dq5dfwGos4DO3BwEUkCnQKqgoxRIEnAag8MIHHdyQ4icAURI4gilZoSnVzG2rSZ4zgBSkyJqraE1QyttDUAALCBYADAhQcKD7/kYHOiHRBnz+ztYWVmN6993Iyq1Mo4dG0WnE3KpVGJmFq1WC8eOHRtrt9vfbDab92zevPmlYtizXMI7bgxvpwEQMwMAPf7442JycpIX06YPPfTQpT09Pf+6Vqv9+pIlS86p1WrodDqcpqkul8vS8zwcOHgQO19+BYONGm6++gr0VsqIZ2bMbicCaw1SCVjHQJSAwzjb6RxFQOFrHUXQSQQVh/DnIzyzivHsahgDUIkNAwlSlUKnxghMRgAQkwkFJEAsIWxYkOShXK6ir78P8YxCcoxw6dlXYMOGDVCsMDY+hjiKuVQqaWaWrVYL4+PjC+12+wfNZvPeo0eP/vDOO++cK4bD22+/Xb766qt833336bdbqkYnecHp8ccfFwBQ3OHFtPOBBx64sK+v75ZGo/Gr9Xr9upGREZ+ZEUWR1lqjVCoJQYSDhw9j5yuvoATGdRsuwTlLR6Ba80jjBCSleefMIK3BSoGT0Nw7FvQlERBFXcagrRdI4hClZohtqxjPrhaQYYRIxUiSGIlKkKTGAJg1NANaaVhbBth4BAMMDTgEBDzhodHTg3q1jmhSwZ+p4JI1l+PCiy5CqhJMTEwgDEP2fZ+ZWcRxjKmpKczPz+9vt9v/FIbhI/v27dt29913zy6+aBY3CAD6ZGOHk2IAv6gy9ulPf7r8qU99al1PT8/lUsrLarXa+yuVyiXLli3zpZSwqD4FIHzfF3GSYP/+/di9++eQSYJr1l+I81csA8IQYRhC+B5IeoAQABFIK7DSQJqAkwQ6bYM7IRAZ9I/IhACOY7P4UQgd2yygGeLZsxjPnesMIEKcxIiTGKlSJgwohtIaWmlosNmH2hmCgPlPgrUAyDwr+QH6+voQyDI6YzGqYQ8uOe8yrF17AZg0pmem0Wq2nPaAAFAcx5icnMTCwsKhTqfzVBRFL6Zp+sL4+Pjuf/zHfzzu/uppHwJ+/OMfv69cLl+nlFrS29v7vlKptMb3/WWDg4NBrVYDMyNJEiilUgAkhRAM0NT0NF5//XUc3L8fPUEJl5+3GquXDoGiCGEnBHkSwi+BPA/kGQMgEJiVSfcSYwCcdMBRCIQ27ic29rv4b0FhbgDA8+cKyE5oDCBNEKcJ0iQxC68ZShlPoKwXYGZo7S6cyPABM0Gw8QyCJMpBGb29vfBFgHgyRblTx/krLsTaNetQ76ljYaGF6ZlpxFHMhkGEBAhpmqLT6WB6ejoJw3AmSZI34jh+JU3TN+I4/tGf//mfb2dmOllYgU7Gzn/00UfXjoyMfLW/v//a4eFhUSqVXDyD1hppmmoAmoiEFIJSpWh+fh4HDx/G/jf2oTkzheV9vbh41VlY3qhBd9oI4zZIepBBBeSXIDwf8H0IzwM8q2VNU+g0KRhACI7bQMctdgSOTCqIrjQwQmm+jWdXAs+fZz1AGiFODRBM0wSp1mDNuRdwnsDiAoDBmoxXIIJWgCDPGIQWECQhSaJcrqDRqMOXAdI5htcMsLxnJdacvRYrlq8ASUK700az2eRO2AFr1laiJq2mAUophGGIubm5dHZ29u/+5E/+5I9Olh7hLVHBjz/+OJYvX+5fcMEF37rkkks+UK/XAUAzsxYASAgWQkAIIeI4FpPHj9Oru3fT9he2Y9eOlxBNH8d5fT24/rzVuGigD6VWE+HMNNIogiAB4UmQ50FIz8R9IUHCuFtjYRqsNaC1wQI6AVQKpBpQKVgrkFImS1ApWKUGL+gUMlI42guMDhCkUlDQUFqBWYOdu7dGnD9xD2ZhNGsTFVhDQ7t/sXSygmaNJE3QWeggjCPICsEbIMxjFvtGX8feN/ZidmoWvihhycASGloyRD29PaJSqQghBNv3wUSky+WyGhgY8MMwvHbNmjUPfv7znx/ftGnTW6aa/6dl4c4N3XfffYPlcvkyADpJEgghZBzHmJqexnyzhamp4zg+MYFOewEchhioVLGmtwcrLzgfDQlwu4Pw2ChmVApPSpDngyQMEeMuOhsuH1pBKwKx/cxa22S9eC++SXIvAIfhYD0nmY1rbInMnYjMcw2QIAMyhXkvxGxwh2CQJrvQxgg1A9oaBJEhjkw40NCsoCCRRCmiKIQUHiqVCqoDVYRiHnvDOex94+covVbBQLAEw/0jGOwbxODAEuqp96JSLVNroYXR0VFJRGp4eFgePnz4VgCvOGB4Sgzg9ttvJwBcKpV6AQTMLKSUfOjQITz52GMICAhAaFTLWF2rYHDpEHpKJQRKIe10EI+PYS6JQQRIISCkNBecdb7gqQJEBCYL+gxmynclM6A0oJwnUOa5VsgQm309gnHd9hXgQqjbsSAGhLUnIjCZxQcTQGyNgy05ZI0lMy0TGgAGs7YGAxBJawwSRAKKBUgliJMYzVYTJc9HUC6jXC+DPYUxbmNi4QjknI/SvgCSfVRRw8du+ThGlo7g6JGjXC6XAWANAKxfv/4t44C3YgDYvHkzPM+reJ5XYmZ4nof9+/djCTRuufQShHPzkKyh4gjJ/DzCKEZbKxAYAgRhLyzcjgYBpOwCuAsNsIgytEJaAzIPAcYAFFjFhgJWKjcIti7d3p0xsGbz72AwZJ5kky54A5gisllJsLBhgQpFdG0MhAm5+zeOG6wBgiGSCARBljsgCQEJKEKqEnTiCF6zBel58H0flUoFlUYVfkmi1lfHaz/5OVbuWIWLL7kYaZpSEARI07Rh1+7UGcCWLVsIAGq1Wp/neZ5WyujrhcBwvYF4ahqt5rxxnUoBDBBrCLBxsaS7F95yr8yeu7JOnwFBdqexBqQP6IIBaA1WkSGCEgUkJsab0q81CK1zz5DdLaonBkNBk4bzCbAegQldBpEZoYsuhe/ZN2lCgmZwFn7sS8J6BjIAkWwGQUxQQkIkEokyIDQMI3T8DkBAUC8hVSlIkOUjGFLKGoDyli1bOqfMADZu3GhewPOGS6USKaWYAErTBCUBJEkCYe0fRMY1OmPQ1j1rbXc7AYrAUgKeBtizF81FcOO22be7mArJi07BKgFcOugqgcrdlXnU5mvW5u+TNjtW2fiuYYkf85XZ/UKb90EM7RZb2r+tODcKyt8r7GdmhztYg9l+fps6EqWm2ghhwC67rMEzmyMlEAHtzgIgGe1OG1qZC6K1hu/7vQBKp9QAsuuvdb/neVBaswAoDiOUhYBWqXG3lq1DmtqFUUaRw9rGcrObhBDQnoTQHogdaCsAOLaL5mkD0AiAZlv501n5F2kCThP7mCN/pM4r2IwgTYxtMCCgoFgjtYtvCT/jzomhyeEE8z5YmDACtp5AkA051msIGKDIysAZi1mM7lBbXJEFB4AIkgSk9mxmYUJjGEWAILQWmtBKQbMmZobv+/2VSqXc6XRmT5kBPP744wQASqmaSclTlp4HrTVKQph0S5kdaxYnAZIUSEx6ZnJdDcEWcQuRxWi3qzQZqoUpyctzStsYzMaTKJ2ldrCcABJrCElqdIBJAp2k9rm5I02hNSG1oUmzgvUDzgys6XHu96mIVQhMuoALyMIIhrEN+w/EXZGaLWhntnmORZUKAlKYryVJJJBIkhie8BF2QmjDS5BSCr7vD6xcubJs1cqn1gMAqFgDAAmB5vw8qF62b1iZ/DxNgdgujnJewIQBJoCEAEthHSfARCBhQgMLg75BFmFrZf7dyby0ssaW72xDDMXmHpviECeRKRM7o4gTsBJImUDaMH9Km9zdADmzmzV1Z5VsvUBBZAhSRSOhDENgEcQxXstlti6VtV4DGtBAqo0wJYWy7WyEThhCc57tCSECIYRfTMdPmQEopUrOA3ieBykFBLscnS1Vm2aLgjQFKZe/mw/PUho6NQNYBvkRETglEJlQAqEysKWtAYAt0EtNnOfEYoAuA4jNgieJNYYYSFKkKSHVACkjCVPWM7kF6jIES/qACmljXh8yXknBpox5KpkTSFxIa8zPsOaM5nDmr1kj1SkETFVSkPEEzmCICJ7nVdM0PSmt/W/5RYiIXA09VQrt1gK0Z92btm5bm/jPqQIlCaA1NGsIl24xg1iaHU9kgJYiG+sJGib+k7DGwXbHWGTPlu3TzthSAwo5jsFpZBY/ik1twNHGcQqlCLECSKdQbNhAzhy1y+thQoLd2V3on13GYJ8WaBku7vzMDehFaNFlP1k91WIF442MAfhQWucJU8bDnZwhFm/ZANI09bTWUGkKpRS0UhDkQJH1As5FJxata1WI9WQIaYLJBASBlACEAgvKE26tCpULDSgTEjIDUIlJAx3lG1uPY/sBTHEoyQQjiGKkqUCiAaEUUrK737lo66s5QwIFo8iYxQKH4QCiMwQUKoeZJ6Dc9XevZx4h2BlAiiRJ4HslxHEErfLPX3gNeqtcwMnIAqRSCkmaImCGJIFMRcFsePlUgVOVlW2F1iC7q0gKc4EUzOJrYwhwSJ/ZLLKgPB20/D/YAs1Czp+lgRn4i7Ndj9g2h6Tm6zSRSDTg6RQpufdsl0MXSGTmAt9qwxZxtvbu+WKbcLvasZDdW3ixCSAjqTQ0Uq2QUIyUgiw0GR6B4Ps+Wq0WnYxq7kmJI0lipFQuZnYZgCVr4FIw5wEy8sReZiKQcrFTWRDlwZbZLGNoYrHxIDb9s8QOp9p4AWtoOi2APWcADgTqFIgSKKURa8BnZainAsNcrP6wXUADUDnf6cTdZBA5kAZoJpMOEkFrzkMdFbyMoww18tdnbdTJiiHhQUvOB1kg/9oBv7daFj4ZBkDMbGroSud5exEDsLaEjM3HtW3WsOkfk8xIFRYEpEaazazBSpiMwPwhMOfsHquCIVgD49RqBFITBmBBIdu0EGliQkSUIE0ZiSYozY7VzRfdEAHZwnTFapgiErEwHAY0XEhmxYZT0HYhU4ONjMTMsoSOhbQNKM69CCEhyIdPEr4IIMmHhipe0XzhPE84LHBKs4BCKMjYLnLmzXahnMvWjre3H4oI2hMQggsf0u4w1hYIiqzqxo5JVIVdn2EA+5g4wJmCUpPz64yDsIuvUiBOoVOG0hKpZsMu68LOZyoUfWwJSZjFS7VCmqaZ54vT2DzGCVSqoVIFpRRUqsziJxpKM1hlEc269DyCCxLwpETgl1ENaqgHEpUSsr9t+KnM41O1WhWnBQhkZjKLvzjpzXyardUXuHiVGncmCKzMApMFgVlNQIt88QGQVsaV6jQv+KjC4qeFxzS1uCPN09CMGbTvIU6hLPNmgJe71CJzs5o14tTIxKLESMaiOEKSpkjTFCpVjqABlN0EylWo2e72nC3MJGXCYh526SasHoHBHMIjDzHFUIHKccXbJAk7KQaAAmd/AvuhNayyMivdujq+SQSkBVKG2TOu32juMozAbAkfXaB2VeZRoDXYZgBIVU79unCQpN2VQlY2izCcP1n2XmmNOA0RJiHCuIPYqoScRtAtILHdkcIxlcZ/SUGGNk7Z1gEtYneJQFfxKM8SMurbXjPNebjQRbRI2UBLJEnCp4UBCCGUUrnaW5CRTme0rgsFXMADWmfMVxYzUgZ7DE612fna1uS1A0puhzvE7xaV7e5PzeK6CmDq2MH8e2wLUeQZUKmZ0Yk7SBbaaCVtREmIRMVG/5etlyvniu40zO1mysvE2VqJLgxZYAkzBRkAyhbXwo0cBxUApRGtUP5eCtPNThcegLXOF1sV8tUMQWnL27ufs/6CTHnL1kYc3UtG+mUNw7hXVSjvOpeuMq8Apbs8gik6WaGIspmCI++0RtqMoCZaGB9V2DupUW8mUBaxm3KtW/bCR3G4oEgNC+TxWeSsnwGstuAjOc8uinQx58WlbL0ztVJed6asnpwvfHHDnQ4hgLUVTQohkGq2c/jcZyymhAVjoCI1qsEsQE5/b2W35DR/zuVniD7NhCC5IKT7EbZ2TgyQUuAwQjrfhGouIIkjVJoK7aaPhAMQEdzYuCxH73p/ixfFVfftzwkrELWUBmkUWEOCEAzFJ7I2JLiLE0OhnOwMxVwPghBUpN/ZhoDTggeItNaZOwvKgfnaWW+RC+C8BpBZvtsWTiNgf9ewvXYhU1fkKXAJqcv9dVYUyjCGe/kogmq2oObmoRZCowkAAb4BmCREVq5VTLa241g5yih8V9/PJGnWyzN4USXQOglp3r+wY2fY1Qdc3Ldfs8p3OVnDyrIPWKPUjGq1mg2yFEKcXiAQQCdN0wwMOrCUdTTpAiFkCywio08LVFrBhRqDYbuoKThObYnXkDuUmHiui+6fdWZIvNCBmp2Dmm+aGoBRKANkEL4DcWypV2ZH9ZIRalBXypWlg3lqWBB+ZOGrG+0bKZswXowJgo0XEKKgZbXokN+E0804pmyaqdFMuFYxO7CSTzkRxMxhUb9eq9VMnbzAb2efTPMJ6Mjg8O5LYFy3LfemqWX4bB4fJTmiT22GAaML0M0FqOk56GbTAD8r+6WuBbVwymr+FpF+WZjnoiu2v2fstBsHUNeutuoiUeASnBFo5KLSRfIyiKJgNdcbkFGlIggCs/jW06Rp2tFaJ6fUA0xOTlr6mqfjOIYQgsAMkhJRFEGUjLIHhbo37LgWthq5QoG9C2BlocOlkAVAZ5JmBitrNFpDzzehjk9Dtxaglc4FJtlrFfysg3eUi/u4oPdEDk+R/Y8WxWZGAYmz2em2YqmFE3oIsxHc3xWcp4LIdzezzv+wtsDSAj5hsyEv8I0WkKRRTmkdJ0miTqkBbNy4kS0gmUqSBKVSiZiZg6BM7eYsROCDNWcgMMt1M6Mwi555CHt1yO1ohxu0W3Cdx3j7OnquBTU5CdVsAcpq8qUo6AmdPitLUs3CCbJuXBTKu9SV+Fm3UdAf5qkYCsjcVHgpCwFCMLQ2rl1IMm7fvo4moy+kgrfggr9hxzxawyQicMIIGgEYGsITDICiKJpuNpvxaQECoygaj6JIl0olwcwsPIl2HEOIRtGp23zZpYE6xwhdeZUNCXbRzV1nUjDDNhJ0q4V0bAJqdh7Qyu5GYS6mzn0zUZ5UE7lFpbyziBYl6ZQ/mixUZF6ACmwOUaHgLyzuEJZO0gyS2rwXNgp2xea1iLVRvjkvSMg4E0cFyUIKKoQAx4xyUHacCwshEIbhVBiG4ckwgP9pSHn77be7GkBHKZUwM7RS8IOyMQAShcrgL6pac0aqGHtQFvwVUketjLsnAuIE6ZFRxHsPQM3MIaPj9GLOhbq0e2bXW2aRRO7ZCd27Pv+mrfbYmQAOGDoQSZQ3fZCpV2TfF4Y0ct8DUSZidZmApNwrZEQPmTSSrbEKkpCehI6Barlm0mwICCEQRdEEgM5FF110Sg2ALSXZ1Fp3XCNoUC4j0ZbnB3VJu7vRFrKFz7gCnX/NWepoqoB6egbR6/uRjk2ZsFDg1jP6hJGpbJ0LJyFsO7lwGL9AvBQWiXLgJayHIMrJIbOg+WuTa1EULl5TvpCWVyBhQpIzDBLGYECZfRk3b12/8Q55SBEkgRQoB2WruSQXdjsA0vXr15/6NFBrPau1niGiviRJEJQDQHoFciM3gpz16oZcGY/qskNtYj4D4DhBeuQo0vFxcKTNlWOVpUqMrI7blVSTc/XZTi4idys7I6fNJ6tBcQbhikJ5C1j2vMvv5mRQ3kWUbytyRi5s6qm54FWMJE5bCbl764JERj0LQRDkoVqtQmkFz/MQxzGSJGkDSPr7+0+dB3Ao+PDhwwtKqaPWG+hKtYpQa6TMpt/PXmdn+SfmXcUQwVlaR0JAN5tIDh5EOjWdU7mWU+jOfqlr5xcXn4qLn7ljARLSLjiyne/cuLv4ZBfDeAD3M/Z1XVrmQKWgwk63Mdy5eOsRQMI5I/tz1mYd1+88B5HplxRmFlG9XofWGlJK6nQ6SJJkCiepQPhWPIATI+j7779/zMYm9AwMoqUUUq0hPIlUUFevn1tzIi4ga4cDLKGiNdTEcSTjY+BOnKFtQ57onCJFHkZyxC5yoFcsmrhKWhavhYUF+XMqhgKR73pRBIaWF8xTSQZst3CG7JnBkqCh7QAJDa3JkkDCdhjrnPunQrhxhmQ7hnyU0NvTg1anBSGEaLVamJ2dPQaAZmZm9CkNAVu2bBEAFDNPMDOiOEZQ8gHPRwpASmlinFP7WmUtdeEBslIpy31HMZKxceiZGZsSIuvC6fo1LjJ0OMH1FytmbtfDxmVIAqTILrYoxH9T4qUc4FFRFJLr8rJSARNYWLUSuokeEmQ72Swe0Mp6EJ23o7vrIc2EEWEHUUkpQQBKIkC1XsNsc5ZLpRK1220eHR0dBUAXXXSRPmUhAAB27dplORve7aThBMCr19FOUkjPDHYgYUHSCTGU81ZvQVALHcSjx6BbrYz77tYXOr58EdoXNscHupH8my2+EICUICHzXW+GWECQQ/AyA3GiGBqEzEOD/R2IbgBJhQwge70uL2OTEXKpXjHxcH9DwvM9kBZoVHqgtc4qgEmSxEePHh0HQA6InzIP4PrTlVJHwzCElFIwM0r1GmbmZ7GkvxcRSVMdKbhlDaOjc/ZHJKDmW0gnJgzla108aeSCCP6FYCR/IGnnB2GReI/shBGRU6zS7nYbBjSJfGEKsTjb8dbQzMTQQviyIk+jcXTTAtjODQIgtNnwruIoyA6cJFdRAoShmJ3RSRLw/RJ0zBjsG4TniUwZ3G63Z8bHx2dOhiD0LXsAxwZ2Op0DnU4nAUBpknC90YNmHEN6vrnQ0uXhwua5TgVhNmw6M4t0fMIqglw61737edGiG548N6DFaN/Ym8x3fpanu8W3uxgObTtPICFtyifIei9Ly+bIvOAZslAhMmMRXXxBd3rYlV7a/mlRBH1kRs4FJR861hheMmLFooKZGbOzs4dbrVbrZFUD32ptkQFgbm5un1JqyrJU6B0YwHScmAWXElp6YOFBkwALgqb8Hk/PIZqahoJ5rmyt3cjs7NcQ9pGQksh/XxC0kPa5gBbFfzPPzd+X5uekZ9+L+Z4QEp4nIIWElARfmsWXQsKTAlISPCEgpYAUwnxt/10KMndpHj1B2c9Jyr/n2R1tyhO5IUlB9ueMAUkS8EjCl+YelAKIVKKvpx8L7QVIKTUzY35+fh+AuYsuuujUl4Md0FqxYkUzTdP9Qoil7YUF7usfoENKw4dG1RPQ0ihqtbC9fJxC6BR6ZhZqdiaPj8xmqFOqQGkMrSNARWAVWcmXJYhs44bpsbM2LKTJp7OoIC3YEgDscCk21RbNAnWWgBZoK4GaNoYn2aF9ylLEjLhBd4k4GxDDeX0jlzyYqWGsCUoZsUjWy8KmPlCsc4GNMTAJSC0QkwcFD57ysXL5CnTCDnzfR7vdRhiGYwDC9evX49VXXz3lRBC7uf733nvvs1LK66I41oOVQMx7Pl4KCdJrIPEUSGrAl9BBBZpihHPziOMUotqwdW5RIIEUOE7NqPdyYiZ/xq78q2yVUWeg0JV7qRDDXZ7uXH2etwuwR6iFHsoDc7iyv4VGWYJlwX2D8myAcvCKzGlzl5zBkTys3cEUAqwY2s2lSBg69ZAkGnFiJHBKELQi6MQUxSQ8lLwSyl4ZvY0KRqo+ml4d/QMDGBs/xlJKOTk5ifHx8T0AcDIygJPCBA4NDZGtUe+x9QkReB68/kF8pbUUpcYQ5oM2oj6NuKoQxSnm52PM8gJ0HfA8AU8694hs7Fqi7D1VSLTR1yuts/pCtgiC7U5li7odsKOM/hdZHDfFFt9jzIV1/OkHH8Znr34KSbsCKTnnELLISIuEIZRr9LrS0m65G6u8gqlTDZ0wONTQaYo0ZatWNjUOI6EkCPLBIgB5Acr9AaZVgu8sLIUslZCmCUqlgObn5+MXX3zxZQBi8+bN6WlhADfddJMCgIWFhafn5uaS3t4+v92J+KzhAXrx1WNAfTk40dCxhooTdJoRFmY60HFqFocJgglSGBBv5kSZDiAu9P/DjnbJ0kZbViWwGeRsQXV2J7KDqGBBFmVGJgRDSobPBFISQguz5MWZcYsHA3WVDxe1fbueQqdhyFoiRJ7KWgLYy+YOGAk5HE1sjZiRouIr7Dswi97Bs+EJ13TDmJmZOTQ+Pj6JN52Jd2pAYIYDxsfH9yZJskdKgWarxSuWL4XsHEcSx0hTjSSJELYjtBcSpKleXBNCIZTmClxQF9UrupA0ZZJtx9YJUL7bibKFl8XnFoB5GUNpWtOYBBjCPi98z951kWGEsBijaDDCFXHNWLuiIWnj2pQFsymbwRRKC2gtkGozp0ApDa1SaN3BgQnGspVrsLDQhOf5SgiBsbGx7XEcj/3SL/0SnS5ZgKOExebNm8Moip6UUmKh1dS9A0swXIoRNefBREgShTg27eNcyN+zOZBcTA2pMHmFsgJN5pRFoWhDhTgtusmYxaSNmUdokbgwhA8VFtABRscnGP7CgkjHZ6DgqpwhQGahw6V3WZBiYeEKoTuzpYIkjWwnkYIUKVoLLRxrDmLVqhVozjdRLpfF2NgYJiYmXgYQNRoNPp0MIBsZF0XRU81mE1EUSYbA6hWDSOeOgYRv5uwqK4SwxQ8utAtkvfgFiteQL938OBVL9oXiDxW4/7y4Igp5fP46Lh2jLN4LFCozhV1uF9gaS9euFxJddd1iGdpWKLngBVwfibIyOGayWYPpHtZaQasEvp/iwNgCyv0XolYJEEYRSynFsWPHoh//+MdPAhBbtmxJTysD2LhxowaA6enpp+bn548TETVbLb32vLNR6ozmMifBNiYX4imb9ieNLHwWWmWKQUAU6ueUhYUiSBNdxZRCOMioWesFCt6hWwlUBIF2wbOvC4ZSNIJFBsMs84XnfIe7djcqhjs7SlKzaTrVrCBlgp8f9XH2miuhVAiAWGuNI0eOvDQ/P3905cqVjJM4Pv6kGAARMTPT9u3bj0VR9IyUkmemZ3jp8pUY8dtA2obnF8gTQZl2Pivq6RPFQ1lbViHVQ/a8MGrNpnmOVTOVviL7l7NzomAcXa6fRO7i3U53haVs8anbWxTDRxEksrCzUHOpWjYmiAlaG1LLFcKYzfQRIQntNMGB5llYt+5CzMzMoFwu8/T0NA4fPvxMFEUT55133kntEz1pXQZbtmwRW7ZsUe12++F2u01h2BFMEheeMwRuHoVfqUIKu2kcwVKIizobLlEQXDoTcErZglq3Sz79JrLNvI/O5fVWCyDyAk132icKBkHdsR+/wEAKO737d3N1MdjNGrBhwJ4tAG13P+WTSMplYP84wx+8Dn09FbQXOiyllAcOHEh27tz5NAAMDw8np6UB7Nq1iwFgamrq0dnZ2QkhBM3OzvIlF61DPRqF70tIz+biWZ7u2rBtGNCFxstCI6Tbg9kOzzwBTlTyFkZ3Fuv72eshZ/ZOzPC6dzUVQWHRQFA0mhO5g+xnMhyQZzWuKzLr+XZnDxChVAZ2HB3AuotvQBS2ACJWSuHQoUM7XnzxxVeWLVvGJ/uA6pNmAJs3b9abNm0Sn/vc5w4tLCz8NyEEZmdn9eDIcpzTk4LiOQSVihkjJwjCkj85aOqu/BJ3q32caLLrOVkjKDRO5hmDyFaYipW9zKuIE3fxYml4145+s+eLBgYXFrnQeNCV7XCXpCHvSSgFhOmOxpHoYlywbg2mpqdRLpcxOTmJffv2PQlgfO3atSf96JiT2mhmlcI8Ozv7jZmZGZXEsYjiBFdcdB682f0IqlV4HuBJS/w4WbQFSeYiERZPQHM/V6RmixJuYeXbQhTcMaELNxS+0d1eTd1hIBd/dEvOutRFJ1y2ggdwzS6cY5ui+m1xWdt2HaJWE3jpYBkj534ItYpEGMYQQog33ngjeuGFFx4FoE62+z/pBuDA4K5du56cnZ193vd9TE5OqrUXXIilcgoeJfADH8JDBgZFUSqm84kZzMVyP53YG18QgnYhbcoVPcjODS8SeHSiq3Ygk7s1Bl06BAZOnPBQ7PEq9Bs4TgO2G6goWuVCCLA/Kj2BhIBXxs/B5Zdfg7nZGfiep8Mw5P379z++Z8+eV5YtW4aT7f5PugE4jdfdd98dNpvNr3c6HWo1myRLFWw4dxhy7gCqjQZ8z5ZRJUFIygpBRTfJjK6Z7MIpZqnQPbPo7TvnnbnWE2a6U5dRMHeDxxOBwZua+Qmvl4+770KoJzDGXZe8AHbrdYHdRwli4ANYuWIQ880FBOUyHThwgHbs2PEQgLkbb7wxxdtwO9kGkKlUjh49+t3x8fGDUkpxfHJSX375BvRFBxGUBEqBbw3AAkKBbPdoNzenYATdkdlCQl60k7m4qxY5cc49hTv/z+XhXYvJbzKi44Q6AN5EoWRQfaFM0RX7u4K/eyWb90pJkCXGtv1LcfnVNyHqtCCl1EREu3fv/vmTTz75xNDQELZs2ZK8KwwAAG/atEn81V/91ejc3Nw30jTFzMw0egaGcMmqXojWYVQaDdjT3yCFCQdUEIt2hYAi41fYr2LRLnbsWjaurUi9FhYeXOQcxKI8/n9ksVGY80L5i1PeCc3FgRiq+/dsV3emgK7UJPYfJ7RK12Pd+Wdjfr6JarWKI0eOYNeuXQ/GcXz0vPPOU3ib5kS9HQaQ3cbGxu4aGxs7TkR0/PiUft/VV6LR3INy2UcQ+AYMulAgchSeu2+cUAzqzv9FgUugfJF1zrQV8YGZwpmDTb2o4AT6Rbue/juGQTixtIUcA3TtfGSHXpEnEFSAJ3YP4uIr/gUEUjCImVm88sorRx9//PFHAOhnn302frvW6G0xAJcSfv7zn98zNTV1t9aapqeO85KR5bhkZR3ewhFUenrg+wYDmFBQoGbt4jsFTbFvPhNsgAoTNairLM8uB3dn+hQMoth4zFxo2HtTVo/fDAla4Uq3urkrh11kBMUmBiqcP1CtChyaIkzytbjisgsxP99CuVzG2NgYdu7c+fDk5ORry5YtU4v8yLvDA1jJMh04cOCOo0ePHgcgJieP6xuvvw498z9HtVpCKfAtIBQZJhDZECWcmAoWaWAUswDq2mHZuHfYYks2pKTwNbMp8XYtOP3inV+sVjrypojyCgdKWoLfnGfIugA92SrgDe1bqRB+uLMfl73vVgQeQWkNz/PwyiuvTD3xxBP3AYjXrl0bv51e+m0zAJsS4u/+7u9en56e/opSynqBZbjsnH7I+X2o9vah5BN8QZYboFwnT7bpooDmibpHt6HrbEGyAgx00a/ZCBgXAvKRA4UQILq9ANGbGAUyGVhXslAYfZP5HzfhpKv9jbvS2lpN4PUxYJJuxNVXrsdcs4lyuawnJyfppZde+s6hQ4deGRkZ0U888UT6rjSA4u3AgQN3Hjp06BgDYvTYMX399dehd3436hWJUqUEz4dR4Hq2Umf78dixe5xzAU72VQwDRc+rdf5cabfwMOcAOwCoXBgonBxZpJHdzPdF3py4ewJqPvVZu7qeVXnqfAK6Nr/n+AtBgPAF/EDin3eO4H03fAySNJTSLKUUP/3pTyd+8IMf3AsguuCCC6K3e23eVgNwxNAXvvCFNyYmJr4UxzFNT0+j1tOH69avhJzahXpfP3yfMkDoeQLSs9l8V/9+PrlLFBg7hwO6Bo+4jEDn4gtd+Jls9uQJJV7nBWR2aTKzYMrbfS3KpEwCpnOLgzsjwY7KZ84N2UrW6z0+fnZQolX+IDZcsgZzNvYfPnwYzz///LePHj2669JLL1Vv9+5/xzwAM9Pu3bvvPHTo0D5PSDF69Ki+7oYbsVQdRkVGCGo1lEoEXxpDMMYgCt27yHh4c94estNGwLbrnyk7zPnEafVcYOcKsyfg2WKPlxd9yMs6mbKGE3Owdw5QuzyAzucZuIMjs1mIbsy9yIpRXuAjhsQPdq3CzR/+GLROwcyslMJzzz136J//+Z+/BSDq7++P3om1edsNgIj49ttvp3vuuefosWPH/mp2bhatVgupJr75fZcimHwRvf198AMJzyd4HlmlsEkNZYb6C0M2yQhJCVQQl7jFpWwybXdhp5BSsjv0VQJUgtHGmjvBs1BT2u/J3Duw6Mr92Y685SzvLMxDzJhBkfUVgnzUe8t4fGeAnrNvxbo1K9FqtVGplHnv3r20bdu2eycnJ3ePjIy8I7v/HfMAmzdv1sxMzz333DcOHTr0pBBCHDl8iC++7Eqs7QlRDo+i2uiF7xN8aRbfGIGTdOUaApFN33B6oEI2wC5tpEXwLXfvLvUTILDd7UQSRJ7V/YluT1BUA6HLkWR/M5tj5E4y50IRyI2TIYmgWsHxBYlnD1+Af/HhD6Hd6cDzPI6iWDz77LO7Hn744W/29/er8fHxEO/QTeAdvH3/+9+fP3jw4H8+evRomKYpjU9M8odvvgnV4y+ipxEgKAfwSwTfk/A9ab0BQbpu3Wx4g8gNgQhO2incnN9iv3/2b4VBDS4pI894APIA+GbHkw+QD6Zc7sVu8ak7W+gqNGkbBtikmqSF8SgsIYQH9gL4/VXcv62GC6/4OJYMNBDHCZfLZd6+fXv8wx/+8AtJkhyp1Wrx25n3nzIDcIDwySef/NHhw4e/nqYpHZ+c1ANLluL6i1fBn9yB3iUDKJWk8QQ+oeQL+J6E9KyaF7knIHJ9eMJO1DCewtQWhO0JsNoDQSfIwUz9wS24Z6RKws+UwGSl4a62yCS6lD+c4QEqeALKawHZTCEPSpRQGWhg+25gUl+PD954FZqtFoIg4MnJSfHkk0/+t2eeeeaR/v5+feTIkeid3JTvqAcAgO3btyd79+79//bt27dPCJIHDx7Q17//Jqyko6jpGVR7elAKBDyP4HsE3zNfe1IawsjqAmRB9+9Jae4Fwad7lK4LuGAMThxKwgPIAzkDOEERbHsFsJgt7Fb85gcHWsCoPUBJAD7YK0HWaminFWzdPoJfuvXjbjoKExE9/fTT4w8//PAXe3t7W8uWLevgJAo+/0du3jv5x5wXIKJXh4aGPt/f3/8Pw8PDNDs3xx/7yIfpnoceQ/95vwyVJGCEEKQzUWeaMlIChGYobahYAUPmFE4YthuSbRZhN7YzBum6hMwUM81+QetXYPbcCWJQhRq/q/a4sw8ksuZ+e+iF62dga3SmE7mMoKcXX/9eG2s2fAJrVq/A7FwT1WqVX375ZfHoo49+5fDhwy8NDQ0lr776avJOb8h33AO4tPDhhx/+5v79+x9QSomx0VFesnQ5rr9oJWj0OfQN9aMclOAHEkGJEPgSJc+GA+m8g4DvCRMmfGme+xIlhx+kyLGESy2F9SL23838AGljvEsDi/p/WWgOKcjDCw0jYAm2GQSjBKYSIErgUhmaqij39+P5nSmOhZfjIx++AQvtEEEQ8MLCgvjhD3/49Pe+9727e3t708nJyQ7evpNhTg8PUNALEIDWnj17/qLRaFx58cUXn7d/3z59wwdvFgcOfw1HOoeR9C8HzcwgRmqJOjNvKCWC0gSW+Xxhw/vnR7dkk7+k2e1C5JO2hSB4kuFb1tEAP2nGuOZTrQs6A93VyQSW+dmCWcnCTjuxQylYCyj48Gs1TM+V8L3nKvjXv/UpSDsz0Pd9fvjhh+ceeuihv+np6Zns6+vrzM3NqVOxGU+JB3CagbvuuuuV119//c+OHDkSp2mK8YkJ/vjHfxnVY89ioJKg0qgjCErwSxJBSSIIBIKSQOB7Ztf7BN96gKAkEJQ8BL60zyUC33kBL/MWJfs7nk+Q0gccDrCPBhCaR7b3DCjCft/xBmx/HiWTTYgAWpahZQ1U6oGoDeCuR2Lc8KHbcPZZy5AkCer1utqxY4f47ne/+8U9e/b8xPO89ODBg9EpWgcXvN752xNPPAFmpltvvXXPxRdfPDAyMnJtmiR6cMmwWNJTwe6XtqF69iVIYpUNbJC2z89M9SAIyxlISx/7HsHzpH0kO+VDWKrZ/p5nwoTiEi45ex6XLTsKTn3b+tXd+UMFZXEG9DInYYpPZkSYBMMHUAKLMjRVUB4YxAPfn0ZSfz9+7Vc+ioWFjiv2yK997WuP3XvvvX+xcuXKhfHx8eY7DfxOaQgoegEyFZLoRz/60efr9foVV1111Q0H9u/TF66/RFw1OooXDj6DvlUfwOzxaSjBSAXB8z1T2FEaWiuLxnU2i5DcKaROqykpm8wl7Ng6TwABSsYDkA8WXj7p03HF7uwX7Y71MKCQHfMopKv0GGMRdgyN8lEZ6MfzO5r4+cRq/MEf/BriOIHv+6yUElu3bh391re+9Z8ajcZ0uVxeeCdz/tPNACweZCKi0bVr13620Wh866KLLlq+74039M23fFSMff1rGJ/djcbgOizMzEJK029v2FYJrb1MQ5id8mHP6nEHfAg79FFQPp1TCiAgCeGVjHsXpcLiW7VH1qBgcQDZYf62pdwl/Oa8Y+sF2EOlt4HRCcJ3nyT8zu/+JoKghCiKUalU+J/+6Z+SLVu2/KeJiYkdg4OD8d69e+NTfP1PuQE4UCjuuuuunwwODm5uNBpfWLlypXfkyBH+tU/+K7r7nq9DVHqAvmEkzbat6rFtpzZ1/XxoBLKOYtjZ/LDl42yoMwFSMjRJM8UMthaQje13C293txZg4U4vd6dAyuyYW7KHBCl48EpVtJIy7rx/P371U7+DVWctQ6vVRrVaVT/72c/kN7/5za9s27btO6tWrUoPHTq0cCpQ/2lnAAVPwDfccMM3e3t7r+zp6fl3zKwrlQr9q1/7BL5+33fQf/mnMN9TQdqJsvPZTTWW81ZzKywlcmcQUT6SXXJWPBISUELC83wL3gSKjQGcHWCl8/IvCXtYtD3Y2s72A0so9kCyAlHtwz/euQtXXP8ruPqqSzE/30KlUtGjo6PyG9/4xuP333//3y5btiw+dOhQ61TG/dPSACweaK5Zs+YvK5XK+Rs2bLh5Ynxcn332OeITH70ZD/3gIfRf8+uYl2VzcBTn84LzA0g467TJ+jTIpWec9RNIAbCU8HzfhgBZlPQaaGwPqTC7XttdbzwDCw2y08ZMRlBCqXcJ7rhrJwaWvw8f+5cfRrO5gHK5rFutlvjGN77xxle+8pU/q9frU6VSqQUgOU2u+6nLAn4RQfTJT35y+sILL3yDma8bGRkZnp2Z1uecu4Z6KwJ7XngCfWsug7JsniF1DLo3xSNhUzyZkUB+gSjyfGFSQl+ApIezhzpY13cMWi8ifKgw9YNtzM/IIA/kcAMCMAUIBkZw77f3YF6fg9/+t/8GYRjB8zyO41h861vfmvrSl770x6Ojo9t7e3vbo6OjndPpmnun05spUMXb/vAP/3BzEAR/s27duhVvvLFXX3jJBtHptPHsTx9A//W3odVOwCoxZ/eiqN9Z1CTs2s8KWkMpCJRKkB/Y+E9vggHcDFeRTQB3f4iYoFkC0kPQO4gHH9yN0dlB/P7v/yaiKHI8P2/dujW5++67/2z37t1P9Pf3h5OTk+3TIe6ftgZgjQDMrNevX/8dKeVgEAR/ce655/bvee01vvzq6yhJnsT2bfdh6Ibb0IolyJykkZ8+QoU+P2mMQtjN64Y+SgmgJOB5huRxYDFLA6hwBo3wzIFUcNkFga3H8HsHsGXLq9hzuILf//3/A2ZgNqNSqfCjjz5K99xzz39+7rnnvrN8+fJ4dHT0tIn7p7UBFPBA7Hne3UEQDAZB8McrVqzo2fv6Hr7mhg+Q72/Dc0/ei5Gb/jd0uAKOI1sC5sLUEFs6lgYHGA9vhSISgDazeTmbKLroUOCiMJjNQVYkzARQeAH8eh++du8OjE418Lu/+1tQSrlzE/W2bdvEXXfd9cVHH330q8uWLUtGR0fnTnW+/24ygCI/sMDMfy+EqHqe9wcjIyO1vXv28JXXXE+lUhlP/egeLPvQbUj6BqE6LUiIbBwMJGfTwMkCQUGF07i1gJCezentSlM+/x+FljMD/hiaCV6lAng1/MMdz6Gjl+Lf/7vfQBh2oJRGvV7Xzz//vLjjjjv+64MPPvi3S5cubR87dmweQHqaXufT1gCKeGCmXC7/NTNXLrvsst8ZHh6uvvbabl6/4TKqNxr4/g/vxcj7P4HyivMQtxay4U/SzXwCdbt+ZwhamBHyMN0o5GhesWgqsD0jTinAb9TRbBL+yxeeQv/wRfi3n/oVzM7Ogpm5p6dHv/jii/KOO+740re//e2/Hh4enh8bG5sHEOM0vnmn85srGMFUkiT/0fO88qWXXvrpoaGh8p7XXuNzVq+mjZ/8BLZ+byuqF7wP/Ze/H+2wA1IphD2CvnhAgxsV54SkRqjpZXl+1xmBzgFoUw/wB3ux99Up3PX1F3H1+27GBz94PSYnj4OZuV6v844dO+Sdd975Fbv4cxMTE3On++Kfdmngm902b96MTZs2iW9/+9sLzPyC7/s99Xp97cDAQHlqagq1RgPXXHMN9m9/GmOv/xzD562DrDWgdWLHuUuQFJAerCjE3EEC/ZUE5wRHrfsv1PjtnbWErNQgSr14ZOsubP3+fvzKJ38dGzasx9jYOIiIy+UyduzYIb785S//w3333fc3hcWPTjfE/640AFs55E2bNom77767OTMzs61Wq5Uqlcr5/f39tYWFBYqiiK++9jri1jReffyfUa5W0bfyHLAUdvqm2fluPpGUZpxrfznGqtKopXe9bOG1FpBeAFHtx5EjC/jSf/0J5lq9+I3f/A301GsYn5iA7/u6VCqJn/zkJ+kdd9zx+a1bt35xeHi4+W5a/HeNARSN4L777us888wz21auXNn2ff+8JUuW9GmtxdTxKV6zbh2df+45OPDC05jc+3PUBwZRWzIM+KZylx3hJozCty9IsMofMz2FkCBIiFIZIujFQovxvYdexg9+eBDXvO/D+MhHbsbs7Czm5+dRr9cVAPn9739/6o477vjTp5566hvDw8OdiYmJWev2+d1yXQnvvpuwwEB++tOf/uWrrrrqjy666KIrq9VqJYoibjR6MLhkkPbteQ3bf/YSVM8Qlmy4GvWVZ0MEZWhmECskTDi31sR1tZ/Z1CAAQDg+1sJPnn0DO189jnPPXY8bb7wWzBqTk8chhODe3l6empoSW7du3XnXXXdtPnTo0HNLly4Nx8bGZi3a53fTxXw3GgAA0KZNm2jz5s36Ix/5yJUf/OAH/2D9+vUfXbZs2QgzUxRFGBoeRjkI8Prun2PP63vR0hLVFatQX3k2Sv19SL0yzqku4DJvN2bmYxw6NIs39k1jZlZh5VmrcdVVl6NWq2B8fAJxHKPRaGjf98XOnTuxdevWB7785S//NYDDvb297bm5uebpnOq9Fw0AALBx40a5ZcsWdfbZZy/9+Mc//r9v2LDh35x33nkX9PX1laMoAjNzX18/BUEJ08ePY3J8DNOzc+gkCYJyBQRGEnVA5KFWa2DZsqVYvnwpPE9ienoanU6IarWqq9WqmJubw+OPP374wQcf/C/btm17sFqtNiuVSmtqaqp9upI873kDAIBNmzaJzZs3A4D86Ec/eu3VV1/9GxdccMEtq1evXlmtVr0wDDlNU6pUKlypVsn3fdOuLajr4A9mjTAMsbDQhtaaq9UqVyoVEYYhtm/fHj7xxBPfvffee7+klNozMjISj4+Puxxfv5uv37veANzn2Lhxo7Bz9AY/9rGPfeCKK67YuG7dug+uWrVqaW9vr2BmhGGolVKktSbOBjbY9jIpdalUQrlcFkIIzM/PY9euXZ0XX3zxyR/84Adf37Nnz7PVanVh6dKl7X379jkpF7/rLxzeQzfrDdxnGr7llltuXL9+/S3r1q27cfny5cuXLl3a6/u+W3B4nud2rxBCYG5uDgcOHODDhw8f3rFjxzPPPvvs919//fWfAphbtmxZfOzYsdZ7Yde/Zw1gETZwReFGtVpdfe211161YsWKy4eGhs5qNBojtVqth5kbFjQ2Z2dn94+Ojh7ZvXv3izt27HgZwGEAYb1eTxqNRvvYsWPhe2nh39MGUDSEffv2ie3btzt9dwXAEgA1AIG9E4xCZwbAHACu1WpqcHAw0VqHR44ceUe7dc8YwNv0Oa+88kpvaGhI7Ny5UyRJItI0FVNTU9k1OPfcc0kIwWEYJkeOHElwEk/mOmMAp+dnXvzZTxwGeOZ25nbmduZ25nbmduZ25nbmdub2Xrz9/38GoZRMggRJAAAAAElFTkSuQmCC".into()
    }
    #[cfg(not(target_os = "macos"))] // 128x128 no padding
    {
        "data:image/png;base64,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".into()
    }
}
