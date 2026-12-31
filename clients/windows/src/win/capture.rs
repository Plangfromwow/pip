//! Windows.Graphics.Capture. Full screen (the default): one capture item for
//! the chosen monitor. Private mode (opt-in): one item per top-level window of
//! the bound app instance, composited on black; no window means no frame,
//! and a failed window capture means no frame (never a fallback to the
//! monitor). D3D11 staging readback, then JPEG through WIC.
//!
//! Capture sessions stay open between frames, so Windows keeps its yellow
//! capture border around what is being shared for the whole run: the
//! system's own live indicator, next to the client's disclosure line.

use std::cell::Cell;
use std::collections::{HashMap, HashSet};
use std::sync::{Arc, Mutex, PoisonError};
use std::time::{Duration, Instant};

use freefall_client_core::backend::{Capture, Frame};
use freefall_client_core::privacy::{CapturePlan, TargetBinding, WindowInfo, black_out};
use freefall_client_core::protocol::DisplayInfo;
use windows::Foundation::TypedEventHandler;
use windows::Graphics::Capture::{
    Direct3D11CaptureFrame, Direct3D11CaptureFramePool, GraphicsCaptureItem, GraphicsCaptureSession,
};
use windows::Graphics::DirectX::Direct3D11::IDirect3DDevice;
use windows::Graphics::DirectX::DirectXPixelFormat;
use windows::Graphics::SizeInt32;
use windows::Win32::Foundation::{HMODULE, LPARAM, RECT};
use windows::Win32::Graphics::Direct3D::D3D_DRIVER_TYPE_HARDWARE;
use windows::Win32::Graphics::Direct3D11::{
    D3D11_CPU_ACCESS_READ, D3D11_CREATE_DEVICE_BGRA_SUPPORT, D3D11_MAP_READ, D3D11_MAPPED_SUBRESOURCE,
    D3D11_SDK_VERSION, D3D11_TEXTURE2D_DESC, D3D11_USAGE_STAGING, D3D11CreateDevice, ID3D11Device, ID3D11DeviceContext,
    ID3D11Multithread, ID3D11Texture2D,
};
use windows::Win32::Graphics::Dxgi::IDXGIDevice;
use windows::Win32::Graphics::Gdi::{EnumDisplayMonitors, GetMonitorInfoW, HDC, HMONITOR, MONITORINFO, MONITORINFOEXW};
use windows::Win32::System::RemoteDesktop::ProcessIdToSessionId;
use windows::Win32::System::Threading::GetCurrentProcessId;
use windows::Win32::System::WinRT::Direct3D11::{CreateDirect3D11DeviceFromDXGIDevice, IDirect3DDxgiInterfaceAccess};
use windows::Win32::System::WinRT::Graphics::Capture::IGraphicsCaptureItemInterop;
use windows::Win32::UI::WindowsAndMessaging::MONITORINFOF_PRIMARY;
use windows::core::{BOOL, IInspectable, Interface};

use super::jpeg::Jpeg;
use super::probe;
use crate::frame::{self, Bgra};
use crate::winlist;

const FORMAT: DirectXPixelFormat = DirectXPixelFormat::B8G8R8A8UIntNormalized;
const FIRST_FRAME_WAIT: Duration = Duration::from_secs(2);
/// One frame waiting to be read, one being read, and one free for the next
/// to arrive in: with fewer, a frame that arrives during a read is dropped.
const BUFFERS: i32 = 3;
const NO_FRAME: &str = "capture: Windows.Graphics.Capture sent no frame";

fn err(what: &'static str) -> impl Fn(windows::core::Error) -> String {
    move |e| format!("capture: {what}: {e}")
}

struct D3d {
    device: ID3D11Device,
    context: ID3D11DeviceContext,
    winrt: IDirect3DDevice,
    /// Reused staging texture `(width, height, format, texture)` so consecutive
    /// frames of the same window avoid allocating a new GPU resource every read.
    staging: Mutex<Option<(u32, u32, u32, ID3D11Texture2D)>>,
}

impl D3d {
    fn new() -> Result<D3d, String> {
        let mut device: Option<ID3D11Device> = None;
        let mut context: Option<ID3D11DeviceContext> = None;
        // SAFETY: out pointers are valid for the call.
        unsafe {
            D3D11CreateDevice(
                None,
                D3D_DRIVER_TYPE_HARDWARE,
                HMODULE::default(),
                D3D11_CREATE_DEVICE_BGRA_SUPPORT,
                None,
                D3D11_SDK_VERSION,
                Some(&mut device),
                None,
                Some(&mut context),
            )
        }
        .map_err(err("D3D11 device"))?;
        let device = device.ok_or("capture: no D3D11 device")?;
        let context = context.ok_or("capture: no D3D11 context")?;
        // The frame pools are free-threaded: Windows uses this device from its
        // capture thread while ours copies and maps on the immediate context.
        // The immediate context is not thread-safe on its own.
        let guard: ID3D11Multithread = context.cast().map_err(err("D3D11 multithread"))?;
        // SAFETY: a valid context; the call only sets a flag.
        let _ = unsafe { guard.SetMultithreadProtected(true) };
        let dxgi: IDXGIDevice = device.cast().map_err(err("DXGI device"))?;
        // SAFETY: a valid DXGI device.
        let winrt: IDirect3DDevice = unsafe { CreateDirect3D11DeviceFromDXGIDevice(&dxgi) }
            .and_then(|i| i.cast())
            .map_err(err("WinRT device"))?;
        Ok(D3d {
            device,
            context,
            winrt,
            staging: Mutex::new(None),
        })
    }

    fn read(&self, texture: &ID3D11Texture2D, size: SizeInt32) -> Result<Bgra, String> {
        let mut desc = D3D11_TEXTURE2D_DESC::default();
        // SAFETY: valid out pointer; the staging texture is cached per size/format,
        // copied, mapped and unmapped on this thread, and read only while mapped.
        unsafe {
            texture.GetDesc(&mut desc);
            let key = (desc.Width, desc.Height, desc.Format.0 as u32);
            let staging = {
                let mut cache = self.staging.lock().unwrap_or_else(PoisonError::into_inner);
                if let Some((w, h, fmt, ref tex)) = *cache
                    && (w, h, fmt) == key
                {
                    tex.clone()
                } else {
                    desc.Usage = D3D11_USAGE_STAGING;
                    desc.BindFlags = 0;
                    desc.CPUAccessFlags = D3D11_CPU_ACCESS_READ.0 as u32;
                    desc.MiscFlags = 0;
                    let mut created: Option<ID3D11Texture2D> = None;
                    self.device
                        .CreateTexture2D(&desc, None, Some(&mut created))
                        .map_err(err("staging texture"))?;
                    let tex = created.ok_or("capture: no staging texture")?;
                    *cache = Some((key.0, key.1, key.2, tex.clone()));
                    tex
                }
            };
            self.context.CopyResource(&staging, texture);
            let mut mapped = D3D11_MAPPED_SUBRESOURCE::default();
            self.context
                .Map(&staging, 0, D3D11_MAP_READ, 0, Some(&mut mapped))
                .map_err(err("map"))?;
            let w = (size.Width.max(1) as u32).min(desc.Width);
            let h = (size.Height.max(1) as u32).min(desc.Height);
            let pitch = mapped.RowPitch as usize;
            let row = w as usize * 4;
            // D3D11 guarantees `pitch` bytes per row except the last, which
            // may end right after its pixels: never claim more than that.
            let img = if mapped.pData.is_null() || h == 0 || row == 0 || pitch < row {
                Err("capture: short texture readback".into())
            } else {
                let len = pitch * (h as usize - 1) + row;
                let bytes = std::slice::from_raw_parts(mapped.pData as *const u8, len);
                Bgra::from_rows(w, h, pitch, bytes)
            };
            self.context.Unmap(&staging, 0);
            img
        }
    }
}

/// The newest frame Windows has sent that nobody has read yet.
type Newest = Arc<Mutex<Option<Direct3D11CaptureFrame>>>;

/// A started capture: its frame pool, its session, and where its frames land.
type Running = (Direct3D11CaptureFramePool, GraphicsCaptureSession, Newest);

/// One open capture: an item (monitor or window), its frame pool and session,
/// and the last frame (Windows only sends a frame when something changed).
struct Stream {
    item: GraphicsCaptureItem,
    pool: Direct3D11CaptureFramePool,
    session: GraphicsCaptureSession,
    newest: Newest,
    size: SizeInt32,
    last: Option<Bgra>,
    /// The running capture has sent no frame yet.
    waiting: bool,
    /// The content size the capture was last started again for.
    regrown: Option<SizeInt32>,
}

impl Stream {
    fn open(d3d: &D3d, item: GraphicsCaptureItem) -> Result<Stream, String> {
        let size = item.Size().map_err(err("item size"))?;
        let (pool, session, newest) = Self::start(d3d, &item, size)?;
        Ok(Stream {
            item,
            pool,
            session,
            newest,
            size,
            last: None,
            waiting: true,
            regrown: None,
        })
    }

    fn start(d3d: &D3d, item: &GraphicsCaptureItem, size: SizeInt32) -> Result<Running, String> {
        let pool = Direct3D11CaptureFramePool::CreateFreeThreaded(&d3d.winrt, FORMAT, BUFFERS, size)
            .map_err(err("frame pool"))?;
        // Windows keeps the frames nobody took and drops every new one once
        // all buffers are full, and it only sends a frame when something
        // changed. Frames left in the pool until the next read are therefore
        // the oldest since the last read, and after a few quick changes the
        // screen's final state is never seen. So each frame is taken as it
        // arrives (on Windows' own thread: the pool is free threaded) and the
        // one before it handed back: what waits here is always the newest.
        let newest = Newest::default();
        let slot = newest.clone();
        pool.FrameArrived(&TypedEventHandler::<Direct3D11CaptureFramePool, IInspectable>::new(
            move |pool, _| {
                if let Some(pool) = pool.as_ref() {
                    while let Ok(f) = pool.TryGetNextFrame() {
                        if let Some(old) = slot.lock().unwrap_or_else(PoisonError::into_inner).replace(f) {
                            let _ = old.Close();
                        }
                    }
                }
                Ok(())
            },
        ))
        .map_err(err("frame handler"))?;
        let session = pool.CreateCaptureSession(item).map_err(err("session"))?;
        session.StartCapture().map_err(err("start"))?;
        Ok((pool, session, newest))
    }

    fn take(&self) -> Option<Direct3D11CaptureFrame> {
        self.newest.lock().unwrap_or_else(PoisonError::into_inner).take()
    }

    /// Reads the newest frame into `last`. Waits for the first frame of a
    /// capture; later, an unchanged screen reuses the previous one. Ok means
    /// `last` holds a frame of the running capture. On an error the stream
    /// is not to be used again (`WinCapture::latest` drops it).
    fn update(&mut self, d3d: &D3d) -> Result<(), String> {
        let mut deadline = Instant::now()
            + if self.last.is_none() {
                FIRST_FRAME_WAIT
            } else {
                Duration::ZERO
            };
        loop {
            if let Some(f) = self.take() {
                let read = Self::read(d3d, &f);
                let _ = f.Close(); // hands the buffer back to the pool
                // A minimized window can send a frame with no pixels: the last
                // frame with pixels stands, and no buffers are made for it.
                if let Some((img, content)) = read? {
                    self.last = Some(img);
                    self.waiting = false;
                    let cut_off = frame::cut_off([content.Width, content.Height], [self.size.Width, self.size.Height]);
                    if cut_off && self.regrown != Some(content) {
                        // The window or monitor grew past the buffers, so this
                        // frame holds only their part of it. New buffers alone
                        // would leave it that way until the window next redraws.
                        // A capture always sends a first frame: start one at the
                        // new size and wait for it. Once per size, so this cannot
                        // loop. The old capture is closed first: on Windows 10 a
                        // capture started while another of the same item is open
                        // never sends a frame (public #3385). From here the
                        // cut-off picture no longer stands: the new capture's
                        // first frame does, or this read fails (it did not start,
                        // or sent nothing in time) and the caller drops the
                        // stream, so no old picture passes for a current one.
                        self.close();
                        self.last = None;
                        self.regrown = Some(content);
                        let (pool, session, newest) = Self::start(d3d, &self.item, content)?;
                        (self.pool, self.session, self.newest, self.size) = (pool, session, newest, content);
                        self.waiting = true;
                        deadline = Instant::now() + FIRST_FRAME_WAIT;
                    }
                }
            }
            if (self.last.is_some() && !self.waiting) || Instant::now() >= deadline {
                break;
            }
            std::thread::sleep(Duration::from_millis(10));
        }
        if self.last.is_none() {
            return Err(NO_FRAME.into());
        }
        Ok(())
    }

    /// A frame's pixels and its content size, or none when it has no pixels.
    /// A window smaller than the buffers is read as its content part; a
    /// larger one is cut off at them.
    fn read(d3d: &D3d, f: &Direct3D11CaptureFrame) -> Result<Option<(Bgra, SizeInt32)>, String> {
        let content = f.ContentSize().map_err(err("content size"))?;
        if !frame::has_pixels(content.Width, content.Height) {
            // A minimized or mid-resize window sends an empty frame: skip it
            // (new buffers at that size would fail with E_INVALIDARG).
            return Ok(None);
        }
        let surface = f.Surface().map_err(err("surface"))?;
        let access: IDirect3DDxgiInterfaceAccess = surface.cast().map_err(err("surface access"))?;
        // SAFETY: the surface wraps a D3D11 texture on our device.
        let texture: ID3D11Texture2D = unsafe { access.GetInterface() }.map_err(err("texture"))?;
        Ok(Some((d3d.read(&texture, content)?, content)))
    }

    /// Ends the capture (and its border) and hands back the frame still waiting.
    fn close(&self) {
        let _ = self.session.Close();
        let _ = self.pool.Close();
        if let Some(f) = self.take() {
            let _ = f.Close();
        }
    }
}

impl Drop for Stream {
    fn drop(&mut self) {
        self.close();
    }
}

#[derive(Clone, PartialEq, Eq)]
struct Monitor {
    handle: HMONITOR,
    /// `[left, top, right, bottom]`, physical pixels.
    rect: [i32; 4],
    /// Windows GDI device name, e.g. `\\.\DISPLAY3`.
    device: String,
}

unsafe extern "system" fn collect_monitor(m: HMONITOR, _: HDC, _: *mut RECT, lparam: LPARAM) -> BOOL {
    // SAFETY: lparam is the &mut Vec<(HMONITOR, bool, RECT, String)> passed below.
    let out = unsafe { &mut *(lparam.0 as *mut Vec<(HMONITOR, bool, RECT, String)>) };
    let mut info = MONITORINFOEXW::default();
    info.monitorInfo.cbSize = size_of::<MONITORINFOEXW>() as u32;
    // SAFETY: valid monitor handle from the enumeration and a sized MONITORINFOEXW whose first field is MONITORINFO.
    if unsafe { GetMonitorInfoW(m, (&mut info as *mut MONITORINFOEXW).cast::<MONITORINFO>()) }.as_bool() {
        let len = info
            .szDevice
            .iter()
            .position(|&c| c == 0)
            .unwrap_or(info.szDevice.len());
        let device = String::from_utf16_lossy(&info.szDevice[..len]);
        out.push((
            m,
            info.monitorInfo.dwFlags & MONITORINFOF_PRIMARY != 0,
            info.monitorInfo.rcMonitor,
            device,
        ));
    }
    BOOL(1)
}

/// Monitors, the primary first: display 1 is the primary monitor.
fn monitors() -> Vec<Monitor> {
    let mut found: Vec<(HMONITOR, bool, RECT, String)> = Vec::new();
    // SAFETY: the callback only pushes into `found`, which outlives the call.
    let _ = unsafe { EnumDisplayMonitors(None, None, Some(collect_monitor), LPARAM(&mut found as *mut _ as isize)) };
    found.sort_by_key(|(_, primary, r, _)| (!primary, r.left, r.top));
    found
        .into_iter()
        .map(|(handle, _, r, device)| Monitor {
            handle,
            rect: [r.left, r.top, r.right, r.bottom],
            device,
        })
        .collect()
}

pub struct WinCapture {
    d3d: D3d,
    jpeg: Jpeg,
    monitors: Vec<Monitor>,
    /// Open streams: monitors keyed by -(display id), windows by HWND.
    streams: HashMap<isize, Stream>,
    /// Private mode: the bound app instance. None: full screen only.
    target: Option<TargetBinding>,
    /// The trait's pre-grab mask query cannot return an error. Consume its
    /// status once in grab; direct grabs must perform their own pre-check.
    mask_check: Cell<Option<Result<(), String>>>,
    /// Longest encoded frame edge in pixels (default `frame::MAX_EDGE`).
    max_edge: u32,
}

impl WinCapture {
    pub fn new(target: Option<TargetBinding>) -> Result<WinCapture, String> {
        Self::with_max_edge(target, None)
    }

    pub fn with_max_edge(target: Option<TargetBinding>, max_edge: Option<u32>) -> Result<WinCapture, String> {
        let mut session = 0u32;
        // SAFETY: a plain out-parameter call on this process's own id.
        let session = unsafe { ProcessIdToSessionId(GetCurrentProcessId(), &mut session) }
            .ok()
            .map(|_| session);
        let supported =
            GraphicsCaptureSession::IsSupported().map_err(|e| format!("{} ({:#010x})", e.message(), e.code().0));
        // Windows' privacy consent and AppPrivacy Group Policy for programmatic screen capture.
        let consent = super::consent_status("graphicsCaptureProgrammatic");
        if let Some(why) = frame::capture_unavailable(session, consent, supported, target.is_some()) {
            return Err(why);
        }
        let monitors = monitors();
        if monitors.is_empty() {
            return Err("capture: no monitor".into());
        }
        Ok(WinCapture {
            d3d: D3d::new()?,
            jpeg: Jpeg::new()?,
            monitors,
            streams: HashMap::new(),
            target,
            mask_check: Cell::new(None),
            max_edge: max_edge.unwrap_or(frame::MAX_EDGE).clamp(160, frame::MAX_EDGE),
        })
    }

    pub(crate) fn set_target(&mut self, target: TargetBinding) {
        self.streams.clear();
        self.mask_check.set(None);
        self.target = Some(target);
    }

    fn interop() -> Result<IGraphicsCaptureItemInterop, String> {
        windows::core::factory::<GraphicsCaptureItem, IGraphicsCaptureItemInterop>().map_err(err("interop"))
    }

    /// Re-enumerate monitors and drop streams whose layout moved (#748).
    /// The session calls this at the top of every capture cycle, so
    /// bounds, the display list and the frame crop can never disagree
    /// with live window/input coordinates. Cheap (EnumDisplayMonitors
    /// only); a failed enumeration keeps the last known layout.
    fn refresh_layout(&mut self) {
        let fresh = monitors();
        if fresh.is_empty() {
            return;
        }
        let old_pairs: Vec<(isize, [i32; 4])> = self.monitors.iter().map(|m| (m.handle.0 as isize, m.rect)).collect();
        let new_pairs: Vec<(isize, [i32; 4])> = fresh.iter().map(|m| (m.handle.0 as isize, m.rect)).collect();
        for key in winlist::stale_monitor_keys(&old_pairs, &new_pairs) {
            self.streams.remove(&key);
        }
        self.monitors = fresh;
    }

    fn monitor_stream(&mut self, display: u32) -> Result<(&Bgra, [i32; 4]), String> {
        self.refresh_layout();
        let (handle, rect) = self
            .monitors
            .get(display.wrapping_sub(1) as usize)
            .map(|m| (m.handle, m.rect))
            .ok_or("capture: unknown display")?;
        let private = self.target.is_some();
        let key = -(display as isize);
        if !self.streams.contains_key(&key) {
            // SAFETY: a monitor handle from EnumDisplayMonitors.
            let interop = Self::interop().map_err(|e| annotate_runtime_error(e, private))?;
            let item: GraphicsCaptureItem = unsafe { interop.CreateForMonitor(handle) }
                .map_err(err("monitor item"))
                .map_err(|e| annotate_runtime_error(e, private))?;
            let stream = Stream::open(&self.d3d, item).map_err(|e| annotate_runtime_error(e, private))?;
            self.streams.insert(key, stream);
        }
        let img = self.latest(key).map_err(|e| annotate_runtime_error(e, private))?;
        Ok((img, rect))
    }

    /// The newest frame of the open stream `key`. A stream whose read failed
    /// (a restart that did not start or sent no frame, a failed readback) is
    /// closed and dropped, never kept with no running capture: the error goes
    /// to the caller, and the next frame opens a fresh capture.
    fn latest(&mut self, key: isize) -> Result<&Bgra, String> {
        let d3d = &self.d3d;
        let stream = self.streams.get_mut(&key).ok_or(NO_FRAME)?;
        if let Err(e) = stream.update(d3d) {
            self.streams.remove(&key);
            return Err(e);
        }
        self.streams
            .get(&key)
            .and_then(|s| s.last.as_ref())
            .ok_or_else(|| NO_FRAME.into())
    }

    fn read_private_window(&mut self, hwnd: isize) -> Result<frame::WindowRead, String> {
        if !self.streams.contains_key(&hwnd) {
            let interop = Self::interop().map_err(|e| annotate_runtime_error(e, true))?;
            // SAFETY: a top-level window handle of the bound target, checked above.
            let item: Result<GraphicsCaptureItem, _> = unsafe { interop.CreateForWindow(probe::hwnd(hwnd)) };
            let item = match item {
                Ok(item) => item,
                Err(e) => {
                    return Ok(frame::WindowRead::Refused(annotate_runtime_error(
                        err("window item")(e),
                        true,
                    )));
                }
            };
            let stream = Stream::open(&self.d3d, item).map_err(|e| annotate_runtime_error(e, true))?;
            self.streams.insert(hwnd, stream);
        }
        let img = self.latest(hwnd).map_err(|e| annotate_runtime_error(e, true))?;
        Ok(frame::WindowRead::Pixels(img.clone()))
    }

    fn encode(&self, img: Bgra, owner: Option<TargetBinding>) -> Result<Frame, String> {
        let img = frame::fit(img, self.max_edge);
        Ok(Frame {
            jpeg: self.jpeg.encode(&img)?,
            width: img.width,
            height: img.height,
            owner,
        })
    }
}

fn annotate_runtime_error(err: String, private: bool) -> String {
    if frame::is_access_denied_error(&err)
        && let Err(denial) = super::consent_status("graphicsCaptureProgrammatic")
    {
        return denial.capture_message().into();
    }
    frame::annotate_wgc_runtime_error(err, private)
}

fn intersect(a: [f64; 4], b: [f64; 4]) -> Option<[f64; 4]> {
    let x1 = a[0].max(b[0]);
    let y1 = a[1].max(b[1]);
    let x2 = (a[0] + a[2]).min(b[0] + b[2]);
    let y2 = (a[1] + a[3]).min(b[1] + b[3]);
    (x2 > x1 && y2 > y1).then_some([x1, y1, x2 - x1, y2 - y1])
}

impl Capture for WinCapture {
    fn refresh(&mut self) {
        self.mask_check.set(None);
        self.refresh_layout();
        // Planning may skip grab altogether when the bound window goes away.
        if let Some(target) = self.target {
            self.streams.retain(|h, _| live_private_window(*h, target));
        }
    }

    fn displays(&self) -> Vec<DisplayInfo> {
        // Per-monitor DPI aware: points are physical pixels on Windows.
        self.monitors
            .iter()
            .enumerate()
            .map(|(i, m)| DisplayInfo {
                id: i as u32 + 1,
                width_pt: (m.rect[2] - m.rect[0]) as f64,
                height_pt: (m.rect[3] - m.rect[1]) as f64,
                scale: 1.0,
                origin: [m.rect[0] as f64, m.rect[1] as f64],
            })
            .collect()
    }

    fn display_for_number(&self, number: u32) -> Option<u32> {
        let wanted = format!(r"\\.\DISPLAY{number}");
        if let Some(index) = self
            .monitors
            .iter()
            .position(|m| m.device.eq_ignore_ascii_case(&wanted))
        {
            return Some(index as u32 + 1);
        }
        (number >= 1 && (number as usize) <= self.monitors.len()).then_some(number)
    }

    fn display_bounds(&self, display: u32) -> Option<[f64; 4]> {
        // Layout is refreshed by the session (refresh()) before this read
        // each capture cycle; never the startup layout (#748).
        let m = self.monitors.get(display.checked_sub(1)? as usize)?;
        Some([
            m.rect[0] as f64,
            m.rect[1] as f64,
            (m.rect[2] - m.rect[0]) as f64,
            (m.rect[3] - m.rect[1]) as f64,
        ])
    }

    fn windows(&self) -> Vec<WindowInfo> {
        if self.target.is_some() {
            probe::windows_for_plan()
        } else {
            // Full-screen planning uses display bounds alone.
            Vec::new()
        }
    }

    fn grab(&mut self, display: u32, plan: &CapturePlan) -> Result<Frame, String> {
        let target = self.target;
        let img = masked_grab(
            plan,
            self.mask_check.take(),
            || match (target, &plan.keep) {
                (None, None) if plan.target_pid.is_none() => {
                    let (img, rect) = self.monitor_stream(display)?;
                    frame::crop(img, [rect[0] as f64, rect[1] as f64], plan.region)
                }
                (Some(target), Some(keep)) if plan.target_pid == Some(target.pid) => {
                    self.private_image(target, plan.region, keep)
                }
                _ => Err("capture: plan does not match the bound target".into()),
            },
            fresh_vault_rects,
        )
        .inspect_err(|_| self.streams.clear())?;
        self.encode(img, target)
    }

    fn password_manager_windows(&self) -> Vec<[f64; 4]> {
        self.password_manager_windows_for(None)
    }

    fn password_manager_windows_for(&self, target_pid: Option<u32>) -> Vec<[f64; 4]> {
        match fresh_vault_rects(target_pid) {
            Ok(rects) => {
                self.mask_check.set(Some(Ok(())));
                rects
            }
            Err(e) => {
                self.mask_check.set(Some(Err(e)));
                Vec::new()
            }
        }
    }
}

impl WinCapture {
    fn private_image(&mut self, target: TargetBinding, region: [f64; 4], keep: &[[f64; 4]]) -> Result<Bgra, String> {
        let windows = probe::fresh_windows();
        // File Explorer's folder windows share a PID with the desktop and taskbars.
        let order = winlist::shared_windows(winlist::paint_order(&windows, target), |hwnd| {
            probe::class_name(probe::hwnd(hwnd))
        });
        let mut wanted = Vec::new();
        let mut hwnds = Vec::new();
        for (hwnd, rect) in order {
            let before = wanted.len();
            for k in keep {
                if let Some(part) = intersect(rect, *k) {
                    wanted.push((hwnd, rect, part));
                }
            }
            // EnumWindows visits each HWND once, even if several keep rects intersect it.
            if wanted.len() != before {
                hwnds.push(hwnd);
            }
        }
        retain_private_streams(&mut self.streams, &hwnds);
        // A refused secondary window is painted black in its place in the
        // paint order (#2538). Refusal of the main window fails the frame.
        let main = wanted
            .iter()
            .max_by(|a, b| (a.1[2] * a.1[3]).total_cmp(&(b.1[2] * b.1[3])))
            .map(|w| w.0);
        let read = frame::read_windows(&hwnds, main, |hwnd| {
            let result = checked_read(|| live_private_window(hwnd, target), || self.read_private_window(hwnd))?;
            if matches!(result, frame::WindowRead::Dropped) {
                self.streams.remove(&hwnd);
            }
            Ok(result)
        })?;
        if read.iter().all(|(_, img)| img.is_none()) {
            return Err("capture: no window of the target app on screen".into());
        }
        Ok(frame::composite_windows(region, &wanted, &read))
    }
}

fn retain_private_streams<T>(streams: &mut HashMap<isize, T>, hwnds: &[isize]) {
    let wanted: HashSet<_> = hwnds.iter().copied().collect();
    streams.retain(|h, _| wanted.contains(h));
}

fn live_private_window(hwnd: isize, target: TargetBinding) -> bool {
    // target_rect checks visibility, owner, process start and matches_bound_window.
    probe::target_rect(probe::hwnd(hwnd), target).is_some()
}

// A previous item can take seconds to start. Check this HWND just before
// opening or reusing its stream, then again after readback.
fn checked_read(
    mut live: impl FnMut() -> bool,
    read: impl FnOnce() -> Result<frame::WindowRead, String>,
) -> Result<frame::WindowRead, String> {
    if !live() {
        return Ok(frame::WindowRead::Dropped);
    }
    let image = read()?;
    if !live() {
        return Ok(frame::WindowRead::Dropped);
    }
    Ok(image)
}

fn fresh_vault_rects(target_pid: Option<u32>) -> Result<Vec<[f64; 4]>, String> {
    let windows = probe::fresh_raw_windows()?;
    Ok(vault_rects(
        windows,
        target_pid,
        probe::image_path,
        probe::title,
        |hwnd| probe::matches_bound_window(probe::hwnd(hwnd)),
    ))
}

fn vault_rects(
    mut windows: Vec<winlist::RawWindow>,
    target_pid: Option<u32>,
    image_path: impl Fn(u32) -> Option<String>,
    title: impl Fn(isize) -> String,
    in_scope: impl Fn(isize) -> bool,
) -> Vec<[f64; 4]> {
    let mut paths = HashMap::new();
    let mut unknown = Vec::new();
    for w in windows.iter_mut().filter(|w| w.on_screen()) {
        let pid = winlist::owner(w).0;
        // A sibling outside the HWND binding cannot obscure a vault in
        // the private composite, even when it has the same PID.
        if target_pid == Some(pid) && !in_scope(w.hwnd) {
            w.excluded_from_capture = true;
        }
        if paths.entry(pid).or_insert_with(|| image_path(pid)).is_none() {
            unknown.push(w.rect());
        }
    }
    let exe = |pid| paths.get(&pid).cloned().flatten();
    let mut hide = winlist::password_manager_rects_for(&windows, target_pid, &exe, &title);
    hide.extend(unknown);
    hide
}

/// Keep the post-grab query strictly after the pixel read, even for two
/// consecutive grabs inside the ordinary window-list cache interval.
fn masked_grab(
    plan: &CapturePlan,
    pre_check: Option<Result<(), String>>,
    grab: impl FnOnce() -> Result<Bgra, String>,
    mut fresh: impl FnMut(Option<u32>) -> Result<Vec<[f64; 4]>, String>,
) -> Result<Bgra, String> {
    let mut hide = plan.hide.clone();
    if plan.hide_password_managers && pre_check.transpose()?.is_none() {
        hide.extend(fresh(plan.target_pid)?);
    }
    let mut img = grab()?;
    if plan.hide_password_managers {
        hide.extend(fresh(plan.target_pid)?);
    }
    // black_out clips every rectangle to the captured region.
    black_out(&mut img.data, img.width, img.height, 4, plan.region, &hide);
    Ok(img)
}

#[cfg(test)]
mod tests {
    use super::*;

    fn plan() -> CapturePlan {
        CapturePlan {
            region: [0., 0., 3., 1.],
            keep: None,
            windows: None,
            hide: Vec::new(),
            target_pid: None,
            hide_password_managers: true,
        }
    }

    fn pixels() -> Result<Bgra, String> {
        Ok(Bgra {
            width: 3,
            height: 1,
            data: vec![255; 12],
        })
    }

    fn window(hwnd: isize, left: i32) -> winlist::RawWindow {
        winlist::RawWindow {
            hwnd,
            pid: 7,
            visible: true,
            bounds: [left, 0, left + 1, 1],
            ..Default::default()
        }
    }

    #[test]
    fn vault_appearing_during_readback_is_masked_alongside_the_pre_grab_vault() {
        let grabbed = Cell::new(false);
        let mut probes = Vec::new();
        let img = masked_grab(
            &plan(),
            None,
            || {
                grabbed.set(true);
                pixels()
            },
            |pid| {
                probes.push(grabbed.get());
                let vault = window(1, if grabbed.get() { 2 } else { 0 });
                Ok(vault_rects(
                    vec![vault],
                    pid,
                    |_| Some("Bitwarden.exe".into()),
                    |_| String::new(),
                    |_| true,
                ))
            },
        )
        .unwrap();
        assert_eq!(probes, [false, true]);
        assert_eq!(img.data, [0, 0, 0, 0, 255, 255, 255, 255, 0, 0, 0, 0]);
    }

    #[test]
    fn session_mask_is_retained_and_only_the_post_grab_probe_is_outstanding() {
        let mut plan = plan();
        plan.hide.push([0., 0., 1., 1.]);
        let mut probes = 0;
        let img = masked_grab(&plan, Some(Ok(())), pixels, |_| {
            probes += 1;
            Ok(vec![[2., 0., 1., 1.]])
        })
        .unwrap();
        assert_eq!(probes, 1);
        assert_eq!(img.data, [0, 0, 0, 0, 255, 255, 255, 255, 0, 0, 0, 0]);
    }

    #[test]
    fn failed_pre_or_post_enumeration_never_returns_pixels() {
        let failed = masked_grab(&plan(), Some(Err("pre".into())), || panic!("grab"), |_| panic!("post"));
        assert_eq!(failed.unwrap_err(), "pre");
        let failed = masked_grab(&plan(), Some(Ok(())), pixels, |_| Err("post".into()));
        assert_eq!(failed.unwrap_err(), "post");
    }

    #[test]
    fn disabled_masking_skips_both_probes() {
        let plan = CapturePlan {
            hide_password_managers: false,
            ..plan()
        };
        let img = masked_grab(&plan, None, pixels, |_| panic!("unexpected probe")).unwrap();
        assert_eq!(img.data, [255; 12]);
    }

    #[test]
    fn unshared_sibling_cannot_cover_a_target_vault() {
        let hidden = vault_rects(
            vec![window(2, 1), window(1, 1)],
            Some(7),
            |_| Some("explorer.exe".into()),
            |h| {
                if h == 1 {
                    "Credential Manager".into()
                } else {
                    "Folder".into()
                }
            },
            |h| h == 1,
        );
        assert_eq!(hidden, [[1., 0., 1., 1.]]);
    }

    #[test]
    fn unreadable_process_image_masks_its_window() {
        let hidden = vault_rects(vec![window(1, 1)], None, |_| None, |_| String::new(), |_| true);
        assert_eq!(hidden, [[1., 0., 1., 1.]]);
    }

    #[test]
    fn stale_scope_prevents_opening_a_stream_or_returning_pixels_after_reparenting() {
        let stale = checked_read(|| false, || panic!("opened an out-of-scope stream")).unwrap();
        assert!(matches!(stale, frame::WindowRead::Dropped));
        let bound = Cell::new(true);
        let changed = checked_read(
            || bound.get(),
            || {
                bound.set(false);
                Ok(frame::WindowRead::Pixels(pixels()?))
            },
        )
        .unwrap();
        assert!(matches!(changed, frame::WindowRead::Dropped));
    }

    #[test]
    fn private_streams_keep_only_the_root_and_live_popup_then_close_on_empty_scope() {
        let mut streams = HashMap::from([(-1, ()), (10, ()), (11, ()), (12, ())]);
        retain_private_streams(&mut streams, &[10, 12]);
        assert_eq!(streams, HashMap::from([(10, ()), (12, ())]));
        retain_private_streams(&mut streams, &[]);
        assert!(streams.is_empty());
    }
}
