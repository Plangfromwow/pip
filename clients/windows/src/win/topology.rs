//! Shared Win32 discovery. HMONITORs stay local to the current enumeration.
use super::probe;
use crate::topology::{self, DesktopSnapshot, MonitorInfo, WindowInfo};
use windows::Win32::Foundation::{LPARAM, RECT};
use windows::Win32::Graphics::Gdi::{EnumDisplayMonitors, GetMonitorInfoW, HDC, HMONITOR, MONITORINFOEXW};
use windows::Win32::UI::HiDpi::{
    DPI_AWARENESS_PER_MONITOR_AWARE, GetAwarenessFromDpiAwarenessContext, GetDpiForMonitor,
    GetThreadDpiAwarenessContext, MDT_EFFECTIVE_DPI,
};
use windows::Win32::UI::WindowsAndMessaging::{GetForegroundWindow, MONITORINFOF_PRIMARY};
use windows::core::BOOL;

#[derive(Clone, PartialEq, Eq)]
pub(super) struct Monitor {
    pub handle: HMONITOR,
    pub rect: [i32; 4],
    pub info: MonitorInfo,
}

fn bounds(r: RECT) -> [i32; 4] {
    [r.left, r.top, r.right - r.left, r.bottom - r.top]
}

unsafe extern "system" fn collect(handle: HMONITOR, _: HDC, _: *mut RECT, param: LPARAM) -> BOOL {
    // SAFETY: synchronous callback, sized extended info and valid out parameters.
    unsafe {
        let out = &mut *(param.0 as *mut Vec<Monitor>);
        let mut raw = MONITORINFOEXW::default();
        raw.monitorInfo.cbSize = size_of::<MONITORINFOEXW>() as u32;
        if !GetMonitorInfoW(handle, &mut raw.monitorInfo).as_bool() {
            return BOOL(0);
        }
        let device_key = String::from_utf16_lossy(raw.szDevice.split(|c| *c == 0).next().unwrap_or_default());
        let gdi_index = device_key.strip_prefix(r"\\.\DISPLAY").and_then(|n| n.parse().ok());
        let (mut dpi_x, mut dpi_y) = (0, 0);
        if GetDpiForMonitor(handle, MDT_EFFECTIVE_DPI, &mut dpi_x, &mut dpi_y).is_err() {
            (dpi_x, dpi_y) = (0, 0);
        }
        let r = raw.monitorInfo.rcMonitor;
        out.push(Monitor {
            handle,
            rect: [r.left, r.top, r.right, r.bottom],
            info: MonitorInfo {
                device_key,
                gdi_index,
                bounds_px: bounds(r),
                work_area_px: bounds(raw.monitorInfo.rcWork),
                primary: raw.monitorInfo.dwFlags & MONITORINFOF_PRIMARY != 0,
                dpi_x,
                dpi_y,
                ..Default::default()
            },
        });
        BOOL(1)
    }
}

pub(super) fn monitors() -> Vec<Monitor> {
    let mut found: Vec<Monitor> = Vec::new();
    // SAFETY: found outlives the synchronous enumeration.
    if !unsafe { EnumDisplayMonitors(None, None, Some(collect), LPARAM(&mut found as *mut _ as isize)) }.as_bool() {
        return vec![];
    }
    let mut infos: Vec<_> = found.iter().map(|m| m.info.clone()).collect();
    topology::normalize(&mut infos);
    for m in &mut found {
        let Some(i) = infos
            .iter()
            .position(|i| i.device_key == m.info.device_key && i.bounds_px == m.info.bounds_px)
        else {
            return vec![];
        };
        m.info = infos.swap_remove(i);
    }
    found.sort_by_key(|m| m.info.id);
    found
}

pub fn layout() -> Vec<MonitorInfo> {
    monitors().into_iter().map(|m| m.info).collect()
}

pub fn dpi_aware() -> bool {
    // SAFETY: read-only thread query.
    unsafe { GetAwarenessFromDpiAwarenessContext(GetThreadDpiAwarenessContext()) == DPI_AWARENESS_PER_MONITOR_AWARE }
}

fn parse_bench_allowlist(spec: &str) -> Result<HashMap<String, String>, String> {
    let mut map = HashMap::new();
    for raw in spec.split(',') {
        let part = raw.trim();
        if part.is_empty() {
            return Err("malformed FREEFALL_BENCH_WINDOWS entry".into());
        }
        let mut it = part.split(':');
        let app = it.next().map(str::trim).filter(|s| !s.is_empty()).ok_or("malformed FREEFALL_BENCH_WINDOWS app")?;
        let hwnd = it.next().ok_or("malformed FREEFALL_BENCH_WINDOWS hwnd")?;
        let pid = it.next().ok_or("malformed FREEFALL_BENCH_WINDOWS pid")?;
        let birth = it.next().ok_or("malformed FREEFALL_BENCH_WINDOWS birth")?;
        if it.next().is_some() {
            return Err("malformed FREEFALL_BENCH_WINDOWS extra field".into());
        }
        let key = format!("hwnd:{hwnd}:{pid}:{birth}");
        if crate::preview::parse_hwnd_hint(&key).is_none() {
            return Err("malformed FREEFALL_BENCH_WINDOWS identity".into());
        }
        if let Some(prev) = map.insert(key, app.to_string())
            && !prev.eq_ignore_ascii_case(app)
        {
            return Err("conflicting FREEFALL_BENCH_WINDOWS identity".into());
        }
    }
    if map.is_empty() {
        return Err("empty FREEFALL_BENCH_WINDOWS".into());
    }
    Ok(map)
}

pub fn refresh(snapshot: &mut DesktopSnapshot) -> Result<(), String> {
    snapshot.update_layout(layout())?;
    let raws = probe::fresh_raw_windows()?;
    let bench_allow: Option<HashMap<String, String>> = std::env::var("FREEFALL_BENCH_WINDOWS")
        .ok()
        .map(|spec| parse_bench_allowlist(&spec))
        .transpose()?;
    // SAFETY: read-only foreground query.
    let front = unsafe { GetForegroundWindow() }.0 as isize;
    snapshot.windows.clear();
    snapshot.foreground_window_id = None;
    for w in raws.iter().filter(|w| w.visible && !w.cloaked && !w.tool) {
        let title = probe::title(w.hwnd);
        if title.trim().is_empty() {
            continue;
        }
        let Some((window_id, mut app)) = probe::inventory_identity(w) else {
            continue;
        };
        if let Some(allow) = &bench_allow {
            let Some(fixture_app) = allow.get(&window_id) else {
                continue;
            };
            app = fixture_app.clone();
        }
        let [l, t, r, b] = w.bounds;
        let bounds_px = [l, t, r.saturating_sub(l), b.saturating_sub(t)];
        let display_id = topology::dominant(&snapshot.monitors, bounds_px).map_or(0, |m| m.id);
        let foreground = w.hwnd == front;
        if foreground {
            snapshot.foreground_window_id = Some(window_id.clone())
        }
        snapshot.windows.push(WindowInfo {
            window_id,
            app,
            title,
            bounds_px,
            display_id,
            foreground,
            minimized: w.iconic,
            ..Default::default()
        });
    }
    Ok(())
}

use freefall_client_core::protocol::{Value, json};
use std::collections::HashMap;
use windows::Win32::UI::WindowsAndMessaging::GetWindowThreadProcessId;

#[derive(Clone, Debug, PartialEq, Eq)]
pub(super) struct Identity {
    pub raw: isize,
    pid: u32,
    birth: u64,
    thread: u32,
}

impl Identity {
    pub fn read(key: &str) -> Option<Self> {
        let (raw, pid, birth) = crate::preview::parse_hwnd_hint(key)?;
        let mut current = 0;
        // SAFETY: synchronous query with a valid PID out parameter.
        let thread = unsafe { GetWindowThreadProcessId(probe::hwnd(raw), Some(&mut current)) };
        (thread != 0 && current == pid && probe::start_time(pid) == Some(birth)).then_some(Self {
            raw,
            pid,
            birth,
            thread,
        })
    }

    pub fn key(&self) -> String {
        format!("hwnd:{}:{}:{}", self.raw, self.pid, self.birth)
    }

    pub fn live(&self) -> bool {
        Self::read(&self.key()).as_ref() == Some(self)
    }

    pub fn front(&self) -> bool {
        // SAFETY: read-only foreground query.
        self.live() && unsafe { GetForegroundWindow() }.0 as isize == self.raw
    }

    pub fn display(&self, monitors: &[MonitorInfo]) -> Option<u32> {
        let w = probe::raw_window(probe::hwnd(self.raw));
        let [x, y, r, b] = w.bounds;
        if w.iconic || w.cloaked || !w.visible {
            return None;
        }
        topology::dominant(monitors, [x, y, r.saturating_sub(x), b.saturating_sub(y)]).map(|m| m.id)
    }
}

#[derive(Default)]
pub(super) struct Targets {
    pub revision: u64,
    pub windows: HashMap<String, Identity>,
    pub tabs: HashMap<String, (String, usize, String)>,
    next: u64,
}

impl Targets {
    pub fn register(&mut self, identity: Identity) -> String {
        if let Some((id, _)) = self.windows.iter().find(|(_, v)| **v == identity) {
            return id.clone();
        }
        self.next += 1;
        let id = format!("w{}", self.next);
        self.windows.insert(id.clone(), identity);
        id
    }

    pub fn inventory(&mut self, ms: &[MonitorInfo], epoch: u64, include_tabs: bool) -> Result<Value, String> {
        let mut snap = DesktopSnapshot::default();
        refresh(&mut snap)?;
        if snap.monitors != ms {
            return Err("stale layout_epoch".into());
        }
        self.revision += 1;
        let mut windows = Vec::new();
        let mut front = None;
        let mut seen = std::collections::HashSet::new();
        let mut seen_tabs = std::collections::HashSet::new();
        for w in snap.windows {
            let Some(identity) = Identity::read(&w.window_id) else {
                continue;
            };
            let id = self.register(identity.clone());
            seen.insert(id.clone());
            if w.foreground {
                front = Some(id.clone());
            }
            let mut tabs = vec![];
            let mut complete = false;
            if include_tabs
                && is_browser(&w.app)
                && let Ok(items) = super::browser_tabs::list_tabs(&w.window_id)
                && identity.live()
            {
                complete = true;
                for t in items {
                    let key = (id.clone(), t.index, t.title.clone());
                    let tid = self
                        .tabs
                        .iter()
                        .find(|(_, v)| **v == key)
                        .map(|(k, _)| k.clone())
                        .unwrap_or_else(|| {
                            self.next += 1;
                            format!("t{}", self.next)
                        });
                    self.tabs.insert(tid.clone(), key);
                    seen_tabs.insert(tid.clone());
                    tabs.push(json!({"tab_id":tid,"index":t.index,"title":t.title,"selected":t.selected}));
                }
            }
            windows.push(
                json!({"window_id":id,"app":w.app,"title":w.title,"bounds_px":w.bounds_px,
                "display_id":w.display_id,"foreground":w.foreground,"minimized":w.minimized,
                "tabs":tabs,"tabs_complete":complete}),
            );
        }
        self.windows.retain(|k, _| seen.contains(k));
        if include_tabs {
            self.tabs.retain(|k, _| seen_tabs.contains(k));
        } else {
            self.tabs.retain(|_, (wid, _, _)| seen.contains(wid));
        }
        let displays: Vec<_> = ms
            .iter()
            .map(|m| {
                json!({"id":m.id,"gdi_index":m.gdi_index,
            "spatial":m.spatial,"aliases":m.aliases,"bounds_px":m.bounds_px,"work_area_px":m.work_area_px,
            "primary":m.primary,"dpi_x":m.dpi_x,"dpi_y":m.dpi_y})
            })
            .collect();
        Ok(json!({"revision":self.revision,"layout_epoch":epoch,"windows":windows,
            "displays":displays,"foreground_window_id":front}))
    }
}

pub(super) fn is_browser(app: &str) -> bool {
    matches!(
        app.to_ascii_lowercase().as_str(),
        "brave" | "chrome" | "msedge" | "firefox" | "vivaldi" | "opera"
    )
}

#[cfg(test)]
mod identity_tests {
    use super::*;

    #[test]
    fn reused_hwnd_never_inherits_an_opaque_id() {
        let mut targets = Targets::default();
        let original = Identity {
            raw: 77,
            pid: 12,
            birth: 11,
            thread: 4,
        };
        let first = targets.register(original.clone());
        assert_eq!(targets.register(original.clone()), first);
        for replacement in [
            Identity { birth: 12, ..original },
            Identity { thread: 5, ..original },
            Identity { pid: 13, ..original },
        ] {
            assert_ne!(targets.register(replacement), first);
        }
        assert_eq!(targets.windows[&first], original);
    }

    #[test]
    fn bench_allowlist_maps_exact_identities_and_rejects_malformed_or_conflicting() {
        let map = parse_bench_allowlist("Brave:11:22:33,Notepad:44:55:66").unwrap();
        assert_eq!(map.get("hwnd:11:22:33").map(String::as_str), Some("Brave"));
        assert_eq!(map.get("hwnd:44:55:66").map(String::as_str), Some("Notepad"));
        assert!(parse_bench_allowlist("Brave:11:22:33,Notepad:11:22:33").is_err());
        assert!(parse_bench_allowlist("Brave:notanint:22:33").is_err());
        assert!(parse_bench_allowlist("Brave:11:22").is_err());
        assert!(parse_bench_allowlist("").is_err());
    }
}
