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
use std::path::PathBuf;
use std::process::Command;
use std::sync::{Arc, Mutex, PoisonError};
use std::time::{Duration, Instant};

use super::topology::{Identity, Targets, is_browser};
use crate::topology::{DesktopSnapshot, DisplayKey, MonitorInfo, resolve};
use freefall_client_core::backend::{Capture, Frame, OpenOutcome};
use freefall_client_core::privacy::{CapturePlan, TargetBinding, WindowInfo, black_out};
use freefall_client_core::protocol::{Destination, DisplayInfo, Value, json};
use windows::Foundation::TypedEventHandler;
use windows::Graphics::Capture::{
    Direct3D11CaptureFrame, Direct3D11CaptureFramePool, GraphicsCaptureItem, GraphicsCaptureSession,
};
use windows::Graphics::DirectX::Direct3D11::IDirect3DDevice;
use windows::Graphics::DirectX::DirectXPixelFormat;
use windows::Graphics::SizeInt32;
use windows::Win32::Foundation::{HMODULE, RECT};
use windows::Win32::Graphics::Direct3D::D3D_DRIVER_TYPE_HARDWARE;
use windows::Win32::Graphics::Direct3D11::{
    D3D11_CPU_ACCESS_READ, D3D11_CREATE_DEVICE_BGRA_SUPPORT, D3D11_MAP_READ, D3D11_MAPPED_SUBRESOURCE,
    D3D11_SDK_VERSION, D3D11_TEXTURE2D_DESC, D3D11_USAGE_STAGING, D3D11CreateDevice, ID3D11Device, ID3D11DeviceContext,
    ID3D11Multithread, ID3D11Texture2D,
};
use windows::Win32::Graphics::Dxgi::IDXGIDevice;
use windows::Win32::System::RemoteDesktop::ProcessIdToSessionId;
use windows::Win32::System::Threading::{AttachThreadInput, GetCurrentProcessId, GetCurrentThreadId};
use windows::Win32::System::WinRT::Direct3D11::{CreateDirect3D11DeviceFromDXGIDevice, IDirect3DDxgiInterfaceAccess};
use windows::Win32::System::WinRT::Graphics::Capture::IGraphicsCaptureItemInterop;
use windows::Win32::UI::WindowsAndMessaging::{
    BringWindowToTop, GetForegroundWindow, GetWindowRect, GetWindowThreadProcessId, IsIconic, SW_RESTORE,
    SetForegroundWindow, ShowWindow,
};
use windows::core::{IInspectable, Interface};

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
        Self::open_with_cursor(d3d, item, true)
    }

    fn open_with_cursor(d3d: &D3d, item: GraphicsCaptureItem, cursor: bool) -> Result<Stream, String> {
        let size = item.Size().map_err(err("item size"))?;
        let (pool, session, newest) = Self::start(d3d, &item, size, cursor)?;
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

    fn start(d3d: &D3d, item: &GraphicsCaptureItem, size: SizeInt32, cursor: bool) -> Result<Running, String> {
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
        if !cursor {
            session
                .SetIsCursorCaptureEnabled(false)
                .map_err(err("disable cursor"))?;
        }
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
        self.update_with_timeout(d3d, FIRST_FRAME_WAIT)
    }

    fn update_with_timeout(&mut self, d3d: &D3d, first_frame_wait: Duration) -> Result<(), String> {
        let mut deadline = Instant::now()
            + if self.last.is_none() {
                first_frame_wait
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
                        let (pool, session, newest) = Self::start(d3d, &self.item, content, true)?;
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

use super::topology::{Monitor, monitors};

pub struct WinCapture {
    d3d: D3d,
    jpeg: Jpeg,
    monitors: Vec<Monitor>,
    layout_epoch: u64,
    targets: Targets,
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
            layout_epoch: 1,
            targets: Targets::default(),
            streams: HashMap::new(),
            target,
            mask_check: Cell::new(None),
            max_edge: max_edge.unwrap_or(frame::MAX_EDGE).clamp(160, frame::MAX_EDGE),
        })
    }

    /// A fresh, cursor-free stream. Inspect frame metadata without copying pixels to the CPU.
    pub(crate) fn check_monitor(expected: &crate::topology::MonitorInfo) -> Result<bool, String> {
        let capture = Self::new(None)?;
        let Some(m) = capture.monitors.iter().find(|m| m.info == *expected) else {
            return Ok(false);
        };
        let interop = Self::interop()?;
        // SAFETY: the handle came from this capture's fresh enumeration.
        let item: GraphicsCaptureItem = unsafe { interop.CreateForMonitor(m.handle) }.map_err(err("monitor item"))?;
        let stream = Stream::open_with_cursor(&capture.d3d, item, false)?;
        let deadline = Instant::now() + FIRST_FRAME_WAIT;
        while Instant::now() < deadline {
            if let Some(frame) = stream.take() {
                let size = frame.ContentSize().map_err(err("content size"));
                let _ = frame.Close();
                let size = size?;
                return Ok([size.Width, size.Height] == expected.bounds_px[2..]);
            }
            std::thread::sleep(Duration::from_millis(10));
        }
        Err(NO_FRAME.into())
    }

    pub(crate) fn set_target(&mut self, target: TargetBinding) {
        self.streams.clear();
        self.mask_check.set(None);
        self.target = Some(target);
    }

    /// Drop every open capture stream and its cached last frame. After a
    /// target/window/display switch the next grab opens a fresh capture and
    /// waits for its own first frame instead of returning pixels from before
    /// the switch.
    fn invalidate_streams(&mut self) {
        self.streams.clear();
        self.mask_check.set(None);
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
        if fresh != self.monitors {
            self.layout_epoch += 1;
            self.targets.windows.clear();
            self.targets.tabs.clear();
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
        if !private {
            // Single-monitor capture: close any previous monitor's WGC session
            // so Windows drops the old yellow capture border immediately.
            self.streams.retain(|k, _| *k == key);
        }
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

impl WinCapture {
    fn infos(&self) -> Vec<MonitorInfo> {
        self.monitors.iter().map(|m| m.info.clone()).collect()
    }
}

/// Never repurpose an existing window on another display. Only a newly
/// discovered matching window may be moved after an explicit launch.
fn find_or_launch(target: &str, monitor: &MonitorInfo, launch: bool, user: u64) -> Result<(Identity, bool), String> {
    let mut snap = DesktopSnapshot::default();
    super::topology::refresh(&mut snap)?;
    let url = is_safe_http_url(target);
    let name = target.to_ascii_lowercase();
    let aliases = window_match_aliases(&name);
    let matches = |app: &str| {
        if url {
            is_browser(app)
        } else {
            app.eq_ignore_ascii_case(&name) || aliases.iter().any(|a| app.eq_ignore_ascii_case(a))
        }
    };
    let mut candidates = snap
        .windows
        .iter()
        .filter(|w| w.display_id == monitor.id && matches(&w.app));
    if let Some(w) = candidates.next() {
        if candidates.next().is_some() {
            return Err("ambiguous window on display".into());
        }
        return Ok((Identity::read(&w.window_id).ok_or("stale window")?, false));
    }
    if !launch || user != super::monitor::user_input_count() {
        return Err("launch refused".into());
    }
    let before: HashSet<_> = probe::fresh_raw_windows()?.into_iter().map(|w| w.hwnd).collect();
    let dir = crate::launch::windows_dir(std::env::var_os("SystemRoot"));
    let (program, mut args, shown) = if url {
        ["brave", "chrome", "edge"]
            .iter()
            .find_map(|app| resolve_launch_program(app, &dir))
    } else {
        resolve_launch_program(target, &dir)
    }
    .ok_or("no supported launch program")?;
    if url || is_browser(&shown) || shown == "Edge" {
        args.extend(["--new-window".into(), "about:blank".into()]);
    }
    Command::new(program).args(args).spawn().map_err(|e| e.to_string())?;
    let until = Instant::now() + Duration::from_secs(4);
    while Instant::now() < until && user == super::monitor::user_input_count() {
        std::thread::sleep(Duration::from_millis(60));
        super::topology::refresh(&mut snap)?;
        if let Some(w) = snap
            .windows
            .iter()
            .filter(|w| matches(&w.app))
            .filter_map(|w| Identity::read(&w.window_id))
            .find(|w| !before.contains(&w.raw))
        {
            return Ok((w, true));
        }
    }
    Err("new window could not be verified".into())
}

impl Capture for WinCapture {
    fn invalidate_streams(&mut self) {
        WinCapture::invalidate_streams(self);
    }

    fn layout_epoch(&self) -> u64 {
        self.layout_epoch
    }

    fn desktop_targets(&mut self, include_tabs: bool) -> Result<Value, String> {
        if self.target.is_some() {
            return Err("private capture".into());
        }
        self.refresh_layout();
        self.targets.inventory(&self.infos(), self.layout_epoch, include_tabs)
    }

    fn destination(&mut self, dest: &Destination) -> Result<Value, String> {
        if self.target.is_some() {
            return Err("private capture".into());
        }
        if dest.revision.is_some_and(|r| r != self.targets.revision) {
            return Err("stale revision".into());
        }
        let ms = self.infos();
        if super::topology::layout() != ms {
            return Err("stale layout_epoch".into());
        }
        let requested = dest
            .display
            .as_ref()
            .map(|v| {
                let key = match v {
                    Value::String(s) => s.parse().map(DisplayKey::Id).unwrap_or(DisplayKey::Alias(s)),
                    _ => DisplayKey::Id(
                        v.as_u64()
                            .and_then(|n| u32::try_from(n).ok())
                            .ok_or("invalid display")?,
                    ),
                };
                resolve(&ms, key).ok_or("unknown or ambiguous display")
            })
            .transpose()?;
        if dest.op == "switch_display" {
            return Ok(json!({"display": requested.ok_or("missing display")?.id}));
        }
        if !matches!(dest.op.as_str(), "focus_window" | "open") {
            return Err("invalid destination".into());
        }
        let opening = dest.op == "open";
        let target = dest.target.as_deref().unwrap_or("").trim();
        let url = is_safe_http_url(target).then_some(target);
        let bench = std::env::var_os("FREEFALL_BENCH_WINDOWS");
        let user = super::monitor::user_input_count();
        if user == u64::MAX {
            return Err("input monitor unavailable".into());
        }
        let (id, window, place) = if let Some(id) = &dest.window_id {
            (
                id.clone(),
                self.targets.windows.get(id).cloned().ok_or("stale window_id")?,
                false,
            )
        } else if opening && !target.is_empty() && dest.tab_id.is_none() {
            let monitor = requested.ok_or("missing display")?;
            let (w, place) = find_or_launch(target, monitor, bench.is_none(), user)?;
            (self.targets.register(w.clone()), w, place)
        } else {
            return Err("missing window_id".into());
        };
        if let Some(spec) = bench.as_ref() {
            let key = window.key();
            if !spec.to_string_lossy().split(',').any(|entry| {
                entry
                    .split_once(':')
                    .is_some_and(|(_, v)| Some(v) == key.strip_prefix("hwnd:"))
            }) || (opening && (url.is_some() || dest.new_tab))
            {
                return Err("benchmark: outside disposable windows".into());
            }
        }
        let tab = dest
            .tab_id
            .as_ref()
            .map(|tid| {
                self.targets
                    .tabs
                    .get(tid)
                    .filter(|(w, _, _)| w == &id)
                    .ok_or("stale tab_id")
            })
            .transpose()?;
        let verify_user = || {
            if super::monitor::user_input_count() == user && window.live() {
                Ok(())
            } else {
                Err("stale window or physical takeover")
            }
        };
        verify_user()?;
        let h = probe::hwnd(window.raw);
        if !place
            && let (Some(m), Some(actual)) = (requested, window.display(&ms))
            && m.id != actual
        {
            return Err("window moved to another display".into());
        }
        focus_hwnd(h);
        let until = Instant::now() + Duration::from_millis(800);
        while !window.front() {
            verify_user()?;
            if Instant::now() >= until {
                return Err("window did not take focus".into());
            }
            std::thread::sleep(Duration::from_millis(20));
        }
        verify_user()?;
        if place {
            use windows::Win32::UI::WindowsAndMessaging::{SWP_NOACTIVATE, SWP_NOZORDER, SetWindowPos, ShowWindow};
            let [x, y, w, height] = requested.ok_or("missing display")?.work_area_px;
            // SAFETY: only a newly launched and revalidated top-level window is placed.
            unsafe {
                let _ = ShowWindow(h, SW_RESTORE);
                SetWindowPos(h, None, x, y, w, height, SWP_NOZORDER | SWP_NOACTIVATE).map_err(err("place window"))?;
            }
        }
        let display = window.display(&ms).ok_or("window is off screen")?;
        if requested.is_some_and(|m| m.id != display) {
            return Err("wrong display".into());
        }
        if let Some((_, index, title)) = tab {
            let expected_clean = super::browser_tabs::clean_tab_title(title);
            let read = || -> Result<bool, String> {
                let tabs = super::browser_tabs::list_tabs(&window.key())?;
                tabs.get(*index)
                    .filter(|t| super::browser_tabs::clean_tab_title(&t.title) == expected_clean)
                    .map(|t| t.selected)
                    .ok_or("stale tab".into())
            };
            if !read()? {
                super::browser_tabs::select_by_index(
                    window.raw,
                    *index,
                    &expected_clean,
                    |_| verify_user().is_ok() && window.front(),
                )?;
            }
            if !read()? {
                return Err("tab selection unverified".into());
            }
        }
        let navigate = opening && (url.is_some() || dest.new_tab);
        if navigate {
            let (_, app) = probe::inventory_identity(&probe::raw_window(h)).ok_or("unknown app")?;
            if !is_browser(&app) {
                return Err("not a browser".into());
            }
            verify_user()?;
            super::input::navigate(&window, url, dest.new_tab || (dest.window_id.is_none() && !place))?;
        }
        verify_user()?;
        if !window.front() || window.display(&ms) != Some(display) || super::topology::layout() != ms {
            return Err("destination changed".into());
        }
        let mut result = json!({"display":display,"window_id":id,"hwnd":window.raw as u64});
        if !navigate && let Some(tid) = &dest.tab_id {
            result["tab_id"] = json!(tid);
        }
        Ok(result)
    }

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
            .position(|m| m.info.device_key.eq_ignore_ascii_case(&wanted))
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

    fn find_window_display(&self, query: &str) -> Option<(u32, String)> {
        let needle = query.trim().to_ascii_lowercase();
        if needle.is_empty() {
            return None;
        }
        let display_rects: Vec<[f64; 4]> = self
            .monitors
            .iter()
            .map(|m| {
                [
                    m.rect[0] as f64,
                    m.rect[1] as f64,
                    (m.rect[2] - m.rect[0]) as f64,
                    (m.rect[3] - m.rect[1]) as f64,
                ]
            })
            .collect();
        let windows = probe::fresh_raw_windows().ok()?;
        let mut fallback: Option<(u32, String)> = None;
        for w in windows {
            if !w.visible || w.iconic || w.cloaked {
                continue;
            }
            let title = probe::title(w.hwnd);
            let exe = probe::image_path(w.pid)
                .map(|p| p.rsplit(['\\', '/']).next().unwrap_or(&p).to_ascii_lowercase())
                .unwrap_or_default();
            let title_low = title.to_ascii_lowercase();
            let matched = title_low.contains(&needle) || exe.contains(&needle);
            if !matched {
                continue;
            }
            let Some(disp_rect) = winlist::display_for_window(w.rect(), &display_rects) else {
                continue;
            };
            let Some(idx) = display_rects.iter().position(|r| *r == disp_rect) else {
                continue;
            };
            let display_id = idx as u32 + 1;
            let label = if title.trim().is_empty() {
                exe
            } else {
                title.replace(['\r', '\n'], " ").trim().to_string()
            };
            // Prefer display 1 (primary monitor) if a match is already here.
            if display_id == 1 {
                return Some((display_id, label));
            }
            if fallback.is_none() {
                fallback = Some((display_id, label));
            }
        }
        fallback
    }

    fn open_target(&mut self, name: &str) -> Result<OpenOutcome, String> {
        let trimmed = name.trim();
        if trimmed.is_empty() {
            return Err("open_not_found: empty target".into());
        }
        let display_rects: Vec<[f64; 4]> = self
            .monitors
            .iter()
            .map(|m| {
                [
                    m.rect[0] as f64,
                    m.rect[1] as f64,
                    (m.rect[2] - m.rect[0]) as f64,
                    (m.rect[3] - m.rect[1]) as f64,
                ]
            })
            .collect();
        let display_for_hwnd = |h: windows::Win32::Foundation::HWND| -> Option<u32> {
            let mut rect = RECT::default();
            // SAFETY: valid out pointer; stale handles return Err.
            unsafe { GetWindowRect(h, &mut rect) }.ok()?;
            let r = [
                rect.left as f64,
                rect.top as f64,
                (rect.right - rect.left) as f64,
                (rect.bottom - rect.top) as f64,
            ];
            let disp_rect = winlist::display_for_window(r, &display_rects)?;
            display_rects.iter().position(|d| *d == disp_rect).map(|i| i as u32 + 1)
        };

        if let Some((hwnd, _)) = probe::bench_window(trimmed)? {
            if std::env::var_os("FREEFALL_BENCH_SWITCH").is_none() {
                return Err("benchmark: open outside switching trial".into());
            }
            // SAFETY: read-only query. Never override an unrelated foreground.
            let front = unsafe { GetForegroundWindow() };
            if !["Brave", "Notepad"]
                .iter()
                .any(|app| probe::bench_window(app).is_ok_and(|w| w.is_some_and(|(h, _)| front == h)))
            {
                return Err("benchmark: lost foreground".into());
            }
            focus_hwnd(hwnd);
            // SAFETY: read-only foreground query.
            if unsafe { GetForegroundWindow() } != hwnd {
                return Err("benchmark: target did not take focus".into());
            }
            self.invalidate_streams();
            return Ok(OpenOutcome {
                kind: "app",
                opened_app: trimmed.to_string(),
                display: display_for_hwnd(hwnd),
            });
        }
        let win_dir = crate::launch::windows_dir(std::env::var_os("SystemRoot"));
        if is_safe_http_url(trimmed) {
            // SAFETY: plain read of the active foreground window before launch.
            let fg_before = unsafe { GetForegroundWindow() };
            let title_before = if fg_before.0.is_null() {
                String::new()
            } else {
                probe::title(fg_before.0 as isize)
            };
            // explorer.exe delegates http/https URLs straight to the default
            // browser's handler without cmd.exe shell interpolation.
            Command::new(win_dir.join("explorer.exe"))
                .arg(trimmed)
                .spawn()
                .map_err(|e| format!("open failed: {e}"))?;
            let browsers = ["brave", "chrome", "msedge", "firefox"];
            let mut exe_cache: HashMap<u32, String> = HashMap::new();
            let started = Instant::now();
            let mut fg;
            let mut fg_title;
            let mut browser_fg;
            loop {
                // SAFETY: plain read of the active foreground window.
                fg = unsafe { GetForegroundWindow() };
                fg_title = if fg.0.is_null() {
                    String::new()
                } else {
                    probe::title(fg.0 as isize)
                };
                browser_fg = is_browser_hwnd(fg, &browsers, &mut exe_cache, &fg_title);
                let title_changed = !fg.0.is_null() && !fg_title.trim().is_empty() && fg_title != title_before;
                if browser_fg || title_changed || started.elapsed() >= Duration::from_millis(1500) {
                    break;
                }
                std::thread::sleep(Duration::from_millis(40));
            }
            let clean_title = |t: &str| {
                let t = t.replace(['\r', '\n'], " ").trim().to_string();
                (!t.is_empty()).then_some(t)
            };
            if browser_fg || (!fg.0.is_null() && clean_title(&fg_title).is_some() && fg_title != title_before) {
                let label = clean_title(&fg_title).unwrap_or_else(|| trimmed.to_string());
                let display = display_for_hwnd(fg);
                self.invalidate_streams();
                return Ok(OpenOutcome {
                    kind: "url",
                    opened_app: label,
                    display,
                });
            }
            // Timed out without a recognized foreground change: fall back to
            // the best matching browser window, or the foreground window.
            let mut found = None;
            for browser in browsers {
                if let Some((d, label)) = self.find_window_display(browser) {
                    found = Some((d, label));
                    break;
                }
            }
            let (display, label) = if let Some((d, label)) = found {
                (Some(d), label)
            } else if !fg.0.is_null() {
                let label = clean_title(&fg_title).unwrap_or_else(|| trimmed.to_string());
                (display_for_hwnd(fg), label)
            } else {
                (None, trimmed.to_string())
            };
            self.invalidate_streams();
            return Ok(OpenOutcome {
                kind: "url",
                opened_app: label,
                display,
            });
        }

        // First try switching to an already-open window (including minimized ones).
        let current_pid = unsafe { GetCurrentProcessId() };
        if let Some((hwnd_raw, label)) = find_matching_window(trimmed, current_pid) {
            let h = probe::hwnd(hwnd_raw);
            focus_hwnd(h);
            let started = Instant::now();
            let mut refocused = false;
            loop {
                // SAFETY: plain read of the active foreground window.
                let fg = unsafe { GetForegroundWindow() };
                if fg.0 == h.0 {
                    break;
                }
                let elapsed = started.elapsed();
                if !refocused && elapsed >= Duration::from_millis(120) {
                    focus_hwnd(h);
                    refocused = true;
                }
                if elapsed >= Duration::from_millis(600) {
                    return Err(format!("could not focus '{label}'"));
                }
                std::thread::sleep(Duration::from_millis(20));
            }
            // Read the display after restoration/activation has settled, so a
            // previously minimized window sits on its restored monitor.
            let display = display_for_hwnd(h);
            self.invalidate_streams();
            return Ok(OpenOutcome {
                kind: "app",
                opened_app: label,
                display,
            });
        }

        // No running window matched: try launching a known local app or browser.
        if let Some((program, args, shown)) = resolve_launch_program(trimmed, &win_dir) {
            Command::new(&program)
                .args(&args)
                .spawn()
                .map_err(|e| format!("open failed for {shown}: {e}"))?;
            std::thread::sleep(Duration::from_millis(450));
            if let Some((hwnd_raw, label)) = find_matching_window(trimmed, current_pid) {
                let h = probe::hwnd(hwnd_raw);
                focus_hwnd(h);
                let display = display_for_hwnd(h);
                self.invalidate_streams();
                return Ok(OpenOutcome {
                    kind: "app",
                    opened_app: label,
                    display,
                });
            }
            self.invalidate_streams();
            return Ok(OpenOutcome {
                kind: "app",
                opened_app: shown,
                display: None,
            });
        }

        Err(format!("open_not_found: no window or app matching '{trimmed}'"))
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
        if let Some((browser, _)) = probe::bench_window("Brave")? {
            // SAFETY: read-only foreground query.
            let front = unsafe { GetForegroundWindow() };
            if front != browser && !probe::bench_window("Notepad")?.is_some_and(|(h, _)| front == h) {
                return Err("benchmark: lost foreground".into());
            }
        }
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

fn capture_single_window_preview(d3d: &D3d, hwnd: isize, wait: Duration) -> Result<frame::WindowRead, String> {
    let interop = WinCapture::interop().map_err(|e| annotate_runtime_error(e, true))?;
    // SAFETY: a single eligible top-level HWND checked immediately before this call.
    // The Stream is dropped before returning so Windows' capture border closes right away.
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
    let mut stream = Stream::open(d3d, item).map_err(|e| annotate_runtime_error(e, true))?;
    stream
        .update_with_timeout(d3d, wait)
        .map_err(|e| annotate_runtime_error(e, true))?;
    match stream.last.take() {
        Some(img) => Ok(frame::WindowRead::Pixels(img)),
        None => Err(NO_FRAME.into()),
    }
}

/// Capture bounded per-window thumbnails for opt-in visual window discovery.
/// Respects Windows capture consent, Session 0 checks, `IsSupported`, display
/// scope, `WDA_EXCLUDEFROMCAPTURE`, and password-manager/unreadable masking.
/// Never captures the full desktop, never moves the pointer, never takes focus,
/// and never writes pixels to disk or logs.
pub(crate) fn capture_window_previews(
    args: &crate::preview::PreviewArgs,
) -> Result<crate::preview::PreviewReport, String> {
    let mut session = 0u32;
    // SAFETY: plain out-parameter call on this process's own id.
    let session = unsafe { ProcessIdToSessionId(GetCurrentProcessId(), &mut session) }
        .ok()
        .map(|_| session);
    let supported =
        GraphicsCaptureSession::IsSupported().map_err(|e| format!("{} ({:#010x})", e.message(), e.code().0));
    let consent = super::consent_status("graphicsCaptureProgrammatic");
    if let Some(why) = frame::capture_unavailable(session, consent.clone(), supported.clone(), true) {
        return Err(why);
    }
    let all_monitors = monitors();
    if all_monitors.is_empty() {
        return Err("capture: no monitor".into());
    }
    let displays: Vec<[f64; 4]> = match args.display {
        Some(number) => {
            let wanted = format!(r"\\.\DISPLAY{number}");
            let m = all_monitors
                .iter()
                .find(|m| m.info.device_key.eq_ignore_ascii_case(&wanted))
                .or_else(|| all_monitors.get(number.checked_sub(1)? as usize))
                .ok_or_else(|| format!("display {number} not found"))?;
            vec![[
                m.rect[0] as f64,
                m.rect[1] as f64,
                (m.rect[2] - m.rect[0]) as f64,
                (m.rect[3] - m.rect[1]) as f64,
            ]]
        }
        None => all_monitors
            .iter()
            .map(|m| {
                [
                    m.rect[0] as f64,
                    m.rect[1] as f64,
                    (m.rect[2] - m.rect[0]) as f64,
                    (m.rect[3] - m.rect[1]) as f64,
                ]
            })
            .collect(),
    };
    let raws = probe::fresh_raw_windows()?;
    let d3d = D3d::new()?;
    let jpeg = Jpeg::new()?;
    let start = probe::memo_start_time();
    let fresh_live = |raw: isize| Some(probe::raw_window(probe::hwnd(raw)));
    let vault_rects_for = |target_pid: u32, target_hwnd: isize| -> Result<Vec<[f64; 4]>, String> {
        let windows = probe::fresh_raw_windows()?;
        Ok(vault_rects(
            windows,
            Some(target_pid),
            probe::image_path,
            probe::title,
            |h| h == target_hwnd,
        ))
    };
    crate::preview::collect_previews(
        args,
        session,
        consent,
        supported,
        &displays,
        &raws,
        &start,
        &probe::image_path,
        &probe::title,
        &probe::owner_hwnd,
        &fresh_live,
        &vault_rects_for,
        &mut |h, wait| capture_single_window_preview(&d3d, h, wait),
        &|img| jpeg.encode(img),
    )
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

fn is_safe_http_url(s: &str) -> bool {
    let trimmed = s.trim();
    let lower = trimmed.to_ascii_lowercase();
    (lower.starts_with("http://") || lower.starts_with("https://"))
        && trimmed.len() <= 2048
        && !trimmed.chars().any(|c| c.is_control() || c.is_whitespace())
}

fn window_match_aliases(needle: &str) -> Vec<&'static str> {
    match needle {
        "chrome" | "google chrome" => vec!["google chrome", "chrome"],
        "brave" | "brave browser" => vec!["brave"],
        "browser" => vec!["brave", "chrome", "msedge", "firefox"],
        "edge" | "microsoft edge" => vec!["msedge", "edge"],
        "firefox" => vec!["firefox"],
        "t3" | "t3 code" | "t3-code" => vec!["t3 code", "t3-code", "t3"],
        "vscode" | "vs code" | "code" | "visual studio code" => vec!["visual studio code", "code", "vscode"],
        "terminal" | "windows terminal" | "powershell" => {
            vec!["windowsterminal", "wt", "powershell", "pwsh", "terminal"]
        }
        "paint" | "mspaint" => vec!["mspaint", "paint"],
        "notepad" => vec!["notepad"],
        "explorer" | "file explorer" => vec!["file explorer", "explorer"],
        "calculator" | "calc" => vec!["calculator", "calculatorapp", "calc"],
        "obsidian" => vec!["obsidian"],
        "spotify" => vec!["spotify"],
        _ => Vec::new(),
    }
}

fn score_window_match(needle: &str, aliases: &[&str], title: &str, exe: &str, iconic: bool) -> Option<u32> {
    let title_low = title.trim().to_ascii_lowercase();
    let exe_low = exe.trim().to_ascii_lowercase();
    let exe_stem = exe_low.strip_suffix(".exe").unwrap_or(&exe_low);
    if title_low.is_empty() && exe_stem.is_empty() {
        return None;
    }
    // For recognized application names, require compatible process identity so an
    // unrelated browser tab titled "Notepad — Windows tips" cannot beat Notepad.
    if !aliases.is_empty() && !exe_stem.is_empty() && exe_stem != "applicationframehost" {
        let exe_ok = exe_stem == needle
            || exe_stem.contains(needle)
            || aliases.iter().any(|alias| exe_stem == *alias || exe_stem.contains(*alias));
        if !exe_ok {
            return None;
        }
    }
    let mut best: Option<u32> = None;
    let mut consider = |score: u32| {
        best = Some(best.map_or(score, |prev| prev.max(score)));
    };
    if title_low == needle || exe_stem == needle {
        consider(100);
    } else if !title_low.is_empty() && title_low.contains(needle) {
        consider(85);
    } else if !exe_stem.is_empty() && exe_stem.contains(needle) {
        consider(75);
    }
    for (idx, alias) in aliases.iter().enumerate() {
        let boost = 10u32.saturating_sub(idx as u32);
        if title_low == *alias || exe_stem == *alias {
            consider(80 + boost);
        } else if !title_low.is_empty() && title_low.contains(*alias) {
            consider(65 + boost);
        } else if !exe_stem.is_empty() && exe_stem.contains(*alias) {
            consider(55 + boost);
        }
    }
    let score = best?;
    Some(if iconic { score.saturating_sub(15) } else { score })
}

fn find_matching_window(query: &str, current_pid: u32) -> Option<(isize, String)> {
    let needle = query.trim().to_ascii_lowercase();
    if needle.is_empty() {
        return None;
    }
    let aliases = window_match_aliases(&needle);
    let windows = probe::fresh_raw_windows().ok()?;
    let mut best: Option<(u32, isize, String)> = None;
    for w in windows {
        if !w.visible || w.cloaked || w.pid == current_pid {
            continue;
        }
        let title = probe::title(w.hwnd);
        if title.starts_with("Freefall") {
            continue;
        }
        let exe = probe::image_path(w.pid)
            .map(|p| p.rsplit(['\\', '/']).next().unwrap_or(&p).to_ascii_lowercase())
            .unwrap_or_default();
        let Some(score) = score_window_match(&needle, &aliases, &title, &exe, w.iconic) else {
            continue;
        };
        let label = if title.trim().is_empty() {
            exe
        } else {
            title.replace(['\r', '\n'], " ").trim().to_string()
        };
        if best.as_ref().is_none_or(|(b, _, _)| score > *b) {
            best = Some((score, w.hwnd, label));
        }
    }
    best.map(|(_, hwnd, label)| (hwnd, label))
}

fn is_browser_hwnd(
    hwnd: windows::Win32::Foundation::HWND,
    browsers: &[&str],
    exe_cache: &mut HashMap<u32, String>,
    title: &str,
) -> bool {
    if hwnd.0.is_null() {
        return false;
    }
    let pid = probe::pid_of(hwnd);
    if pid == 0 {
        return false;
    }
    let exe = exe_cache.entry(pid).or_insert_with(|| {
        probe::image_path(pid)
            .map(|p| p.rsplit(['\\', '/']).next().unwrap_or(&p).to_ascii_lowercase())
            .unwrap_or_default()
    });
    let title_low = title.to_ascii_lowercase();
    browsers
        .iter()
        .any(|name| exe.contains(name) || title_low.contains(name))
}

fn focus_hwnd(hwnd: windows::Win32::Foundation::HWND) {
    // SAFETY: best-effort foreground activation for a top-level window handle
    // we just enumerated; stale handles fail harmlessly.
    unsafe {
        if IsIconic(hwnd).as_bool() {
            let _ = ShowWindow(hwnd, SW_RESTORE);
        }
        let fg = GetForegroundWindow();
        let fg_tid = if fg.0.is_null() {
            0
        } else {
            GetWindowThreadProcessId(fg, None)
        };
        let target_tid = GetWindowThreadProcessId(hwnd, None);
        let cur_tid = GetCurrentThreadId();
        let attached_fg = fg_tid != 0 && fg_tid != cur_tid && AttachThreadInput(cur_tid, fg_tid, true).as_bool();
        let attached_target =
            target_tid != 0 && target_tid != cur_tid && AttachThreadInput(cur_tid, target_tid, true).as_bool();
        let _ = BringWindowToTop(hwnd);
        let _ = SetForegroundWindow(hwnd);
        if attached_target {
            let _ = AttachThreadInput(cur_tid, target_tid, false);
        }
        if attached_fg {
            let _ = AttachThreadInput(cur_tid, fg_tid, false);
        }
    }
}

fn resolve_launch_program(query: &str, windows_dir: &std::path::Path) -> Option<(PathBuf, Vec<String>, String)> {
    if let Some(l) = crate::launch::launch_for(query, windows_dir) {
        return Some((l.program, l.args, l.shown.to_string()));
    }
    let needle = query.trim().to_ascii_lowercase();
    let local_app = std::env::var_os("LOCALAPPDATA").map(PathBuf::from);
    let prog_files = std::env::var_os("ProgramFiles").map(PathBuf::from);
    let prog_x86 = std::env::var_os("ProgramFiles(x86)").map(PathBuf::from);
    let first_existing = |candidates: Vec<PathBuf>, shown: &str| {
        candidates
            .into_iter()
            .find(|p| p.is_file())
            .map(|p| (p, Vec::new(), shown.to_string()))
    };
    match needle.as_str() {
        "paint" | "mspaint" => Some((
            windows_dir.join("System32").join("mspaint.exe"),
            Vec::new(),
            "Paint".to_string(),
        )),
        "brave" | "brave browser" => {
            let mut cands = Vec::new();
            if let Some(p) = &prog_files {
                cands.push(p.join(r"BraveSoftware\Brave-Browser\Application\brave.exe"));
            }
            if let Some(p) = &local_app {
                cands.push(p.join(r"BraveSoftware\Brave-Browser\Application\brave.exe"));
            }
            if let Some(p) = &prog_x86 {
                cands.push(p.join(r"BraveSoftware\Brave-Browser\Application\brave.exe"));
            }
            first_existing(cands, "Brave")
        }
        "chrome" | "google chrome" => {
            let mut cands = Vec::new();
            if let Some(p) = &prog_files {
                cands.push(p.join(r"Google\Chrome\Application\chrome.exe"));
            }
            if let Some(p) = &prog_x86 {
                cands.push(p.join(r"Google\Chrome\Application\chrome.exe"));
            }
            if let Some(p) = &local_app {
                cands.push(p.join(r"Google\Chrome\Application\chrome.exe"));
            }
            first_existing(cands, "Chrome")
        }
        "edge" | "microsoft edge" => {
            let mut cands = Vec::new();
            if let Some(p) = &prog_x86 {
                cands.push(p.join(r"Microsoft\Edge\Application\msedge.exe"));
            }
            if let Some(p) = &prog_files {
                cands.push(p.join(r"Microsoft\Edge\Application\msedge.exe"));
            }
            first_existing(cands, "Edge")
        }
        _ => None,
    }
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

    #[test]
    fn safe_http_url_accepts_web_urls_and_rejects_other_schemes_or_whitespace() {
        assert!(is_safe_http_url("https://excalidraw.com"));
        assert!(is_safe_http_url("http://localhost:3000/test"));
        assert!(!is_safe_http_url("file:///C:/Windows/System32/cmd.exe"));
        assert!(!is_safe_http_url("https://excalidraw.com --bad"));
        assert!(!is_safe_http_url("Brave"));
    }

    #[test]
    fn window_match_scoring_prefers_visible_exact_and_supports_aliases() {
        let aliases = window_match_aliases("t3");
        let vis = score_window_match("t3", &aliases, "freefall - T3 Code", "t3-code.exe", false).unwrap();
        let min = score_window_match("t3", &aliases, "freefall - T3 Code", "t3-code.exe", true).unwrap();
        assert!(vis > min);
        assert!(score_window_match("t3", &aliases, "Notepad", "notepad.exe", false).is_none());

        let browser_aliases = window_match_aliases("browser");
        assert!(score_window_match("browser", &browser_aliases, "Excalidraw - Brave", "brave.exe", false).is_some());

        // Browser tabs whose title mentions another recognized app must not spoof that app.
        let notepad_aliases = window_match_aliases("notepad");
        assert!(score_window_match("notepad", &notepad_aliases, "Notepad - Windows tips - Brave", "brave.exe", false).is_none());
        assert!(score_window_match("notepad", &notepad_aliases, "Untitled - Notepad", "notepad.exe", true).is_some());
        let vscode_aliases = window_match_aliases("vs code");
        assert!(score_window_match("vs code", &vscode_aliases, "main.rs - Visual Studio Code", "Code.exe", false).is_some());
        assert!(score_window_match("vs code", &vscode_aliases, "VS Code docs - Brave", "brave.exe", false).is_none());
    }
}
