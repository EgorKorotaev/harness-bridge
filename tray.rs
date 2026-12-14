#![windows_subsystem = "windows"]
use std::{
    env, fs,
    os::windows::process::CommandExt,
    path::PathBuf,
    process::Command,
    ptr::{null, null_mut},
};
use windows_sys::Win32::{
    Foundation::*,
    System::{LibraryLoader::GetModuleHandleW, Threading::CreateMutexW},
    UI::{Shell::*, WindowsAndMessaging::*},
};

const EVENT: u32 = WM_APP + 10;
const MENU: [(&str, &str); 8] = [
    ("Пауза / Продолжить", "pause"),
    ("Отозвать права", "revoke"),
    ("Статистика", "stats"),
    ("Журнал", "log"),
    ("Настройки", "settings"),
    ("Открыть папку", "folder"),
    ("Перезапуск моста", "restart"),
    ("Выход", "exit"),
];

fn wide(s: &str) -> Vec<u16> {
    s.encode_utf16().chain([0]).collect()
}
fn data() -> PathBuf {
    env::var_os("HARNESS_BRIDGE_HOME").map(PathBuf::from)
        .unwrap_or_else(|| PathBuf::from(env::var_os("LOCALAPPDATA").unwrap()).join("harness-bridge"))
}
fn cmd(op: &str) {
    let (Some(python), Some(cli)) = (env::var_os("HB_PYTHON"), env::var_os("HB_CLI")) else { return };
    let _ = Command::new(python)
        .arg(cli)
        .arg(op)
        .creation_flags(0x08000000)
        .spawn();
}

unsafe fn icon(hwnd: HWND, remove: bool) {
    let mut ni = std::mem::zeroed::<NOTIFYICONDATAW>();
    ni.cbSize = std::mem::size_of::<NOTIFYICONDATAW>() as u32;
    ni.hWnd = hwnd;
    ni.uID = 1;
    if remove {
        Shell_NotifyIconW(NIM_DELETE, &ni);
        return;
    }
    let status = fs::read_to_string(data().join("tray.txt")).unwrap_or_default();
    let age = fs::metadata(data().join("tray.txt"))
        .ok()
        .and_then(|m| m.modified().ok())
        .and_then(|t| t.elapsed().ok())
        .map_or(100, |d| d.as_secs());
    let tip = if age > 20 {
        "Harness Bridge · нет связи с процессом"
    } else {
        status.trim()
    };
    for (a, b) in ni.szTip.iter_mut().take(126).zip(tip.encode_utf16()) {
        *a = b;
    }
    ni.uFlags = NIF_ICON | NIF_TIP | NIF_MESSAGE;
    ni.uCallbackMessage = EVENT;
    ni.hIcon = LoadIconW(
        null_mut(),
        if tip.split('·').nth(1).map(str::trim) == Some("online") {
            IDI_APPLICATION
        } else {
            IDI_WARNING
        },
    );
    let ok = Shell_NotifyIconW(NIM_MODIFY, &ni) != 0 || Shell_NotifyIconW(NIM_ADD, &ni) != 0;
    let _ = fs::write(
        data().join("tray.status"),
        format!("{} {} {} {}", std::process::id(), hwnd as usize, ok, tip),
    );
}

unsafe extern "system" fn proc(hwnd: HWND, msg: u32, w: WPARAM, l: LPARAM) -> LRESULT {
    match msg {
        WM_TIMER => icon(hwnd, false),
        EVENT if l as u32 == WM_RBUTTONUP || l as u32 == WM_LBUTTONUP => {
            let popup = CreatePopupMenu();
            let translated = fs::read_to_string(data().join("tray-menu.txt")).unwrap_or_default();
            for (i, (name, _)) in MENU.iter().enumerate() {
                let text = translated.lines().nth(i).unwrap_or(name);
                AppendMenuW(popup, MF_STRING, i + 1, wide(text).as_ptr());
            }
            let mut point = std::mem::zeroed::<POINT>();
            GetCursorPos(&mut point);
            SetForegroundWindow(hwnd);
            TrackPopupMenu(popup, TPM_RIGHTBUTTON, point.x, point.y, 0, hwnd, null());
            DestroyMenu(popup);
        }
        WM_COMMAND if w > 0 && w <= MENU.len() => {
            cmd(MENU[w - 1].1);
            if w == MENU.len() {
                DestroyWindow(hwnd);
            }
        }
        WM_DESTROY => {
            icon(hwnd, true);
            let _ = fs::remove_file(data().join("tray.status"));
            PostQuitMessage(0);
        }
        _ => return DefWindowProcW(hwnd, msg, w, l),
    }
    0
}

fn main() {
    unsafe {
        let name = wide("HarnessBridgeReleaseTray");
        let mutex = CreateMutexW(null(), 0, name.as_ptr());
        if mutex.is_null() || GetLastError() == ERROR_ALREADY_EXISTS {
            return;
        }
        let instance = GetModuleHandleW(null());
        let cls = WNDCLASSW {
            lpfnWndProc: Some(proc),
            hInstance: instance,
            lpszClassName: name.as_ptr(),
            ..std::mem::zeroed()
        };
        RegisterClassW(&cls);
        let hwnd = CreateWindowExW(
            0,
            name.as_ptr(),
            name.as_ptr(),
            0,
            0,
            0,
            0,
            0,
            null_mut(),
            null_mut(),
            instance,
            null(),
        );
        if hwnd.is_null() {
            return;
        }
        icon(hwnd, false);
        SetTimer(hwnd, 1, 3000, None);
        let mut msg = std::mem::zeroed::<MSG>();
        while GetMessageW(&mut msg, null_mut(), 0, 0) > 0 {
            TranslateMessage(&msg);
            DispatchMessageW(&msg);
        }
    }
}
