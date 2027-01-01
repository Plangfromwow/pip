//! Select a browser-chrome tab through UI Automation on the caller's COM thread.

use std::collections::HashSet;
use std::ffi::c_void;
use std::time::{Duration, Instant};

use windows::Win32::Foundation::HWND;
use windows::Win32::System::Com::{CLSCTX_INPROC_SERVER, CoCreateInstance};
use windows::Win32::UI::Accessibility::{
    CUIAutomation8, IUIAutomation, IUIAutomation2, IUIAutomationElement, IUIAutomationSelectionItemPattern,
    IUIAutomationTreeWalker, UIA_CONTROLTYPE_ID, UIA_CustomControlTypeId, UIA_GroupControlTypeId,
    UIA_PaneControlTypeId, UIA_SelectionItemPatternId, UIA_TabControlTypeId, UIA_TabItemControlTypeId,
    UIA_ToolBarControlTypeId,
};
use windows::Win32::UI::WindowsAndMessaging::GetWindowThreadProcessId;
use windows::core::Interface;

use crate::winlist::matches_spoken_hint;

const CALL_TIMEOUT_MS: u32 = 500;
const OPERATION_TIMEOUT: Duration = Duration::from_secs(6);
const MAX_NODES: usize = 1024;
const MAX_DEPTH: usize = 24;

#[derive(Clone, Copy, Debug, PartialEq, Eq)]
enum Failure {
    Unverified,
    Ambiguous,
}

impl Failure {
    fn message(self) -> String {
        match self {
            Self::Unverified => "no matching spoken window with a verified browser tab",
            Self::Ambiguous => "multiple visible windows or browser tabs match the spoken hint",
        }
        .into()
    }
}

impl From<windows::core::Error> for Failure {
    fn from(_: windows::core::Error) -> Self {
        Self::Unverified
    }
}

type Result<T> = std::result::Result<T, Failure>;

#[derive(Clone)]
struct Root {
    hwnd: isize,
    thread: u32,
    pid: u32,
    element: IUIAutomationElement,
}

struct Tab {
    root: Root,
    strip: IUIAutomationElement,
    item: IUIAutomationElement,
}

fn chrome_container(role: UIA_CONTROLTYPE_ID) -> bool {
    [
        UIA_PaneControlTypeId,
        UIA_GroupControlTypeId,
        UIA_CustomControlTypeId,
        UIA_ToolBarControlTypeId,
    ]
    .contains(&role)
}

fn record_match<T>(found: &mut Option<T>, candidate: T) -> Result<()> {
    if found.is_some() {
        return Err(Failure::Ambiguous);
    }
    *found = Some(candidate);
    Ok(())
}

/// Preserve the distinction between a successful null walker result and a COM
/// error. The generated projection maps successful nulls to E_POINTER.
fn child_or_sibling(
    walker: &IUIAutomationTreeWalker,
    element: &IUIAutomationElement,
    sibling: bool,
) -> Result<Option<IUIAutomationElement>> {
    let vtable = walker.vtable();
    let step = if sibling {
        vtable.GetNextSiblingElement
    } else {
        vtable.GetFirstChildElement
    };
    let mut raw: *mut c_void = std::ptr::null_mut();
    // SAFETY: both input interfaces are live. A non-null successful out pointer
    // transfers one owned reference to the caller on this COM thread.
    unsafe {
        step(walker.as_raw(), element.as_raw(), &mut raw).ok()?;
        Ok((!raw.is_null()).then(|| IUIAutomationElement::from_raw(raw)))
    }
}

struct Discovery<'a> {
    walker: &'a IUIAutomationTreeWalker,
    hint: &'a str,
    deadline: Instant,
    remaining: usize,
    found: Option<Tab>,
}

impl Discovery<'_> {
    fn visit(&mut self, depth: usize) -> Result<()> {
        if depth > MAX_DEPTH || self.remaining == 0 || Instant::now() >= self.deadline {
            return Err(Failure::Unverified);
        }
        self.remaining -= 1;
        Ok(())
    }

    fn scan_children(
        &mut self,
        root: &Root,
        parent: &IUIAutomationElement,
        strip: Option<&IUIAutomationElement>,
        depth: usize,
    ) -> Result<()> {
        let mut next = child_or_sibling(self.walker, parent, false)?;
        while let Some(element) = next {
            self.visit(depth)?;
            // SAFETY: read-only queries on live UIA elements. The raw walker
            // lets us prune at the Document itself, even if it is not a control.
            unsafe {
                if element.CurrentProcessId()? as u32 == root.pid {
                    let role = element.CurrentControlType()?;
                    if role == UIA_TabControlTypeId {
                        self.scan_children(root, &element, Some(&element), depth + 1)?;
                    } else if chrome_container(role) {
                        self.scan_children(root, &element, strip, depth + 1)?;
                    } else if role == UIA_TabItemControlTypeId
                        && let Some(strip) = strip
                        && matches_spoken_hint(&element.CurrentName()?.to_string(), self.hint)
                    {
                        record_match(
                            &mut self.found,
                            Tab {
                                root: root.clone(),
                                strip: strip.clone(),
                                item: element.clone(),
                            },
                        )?;
                    }
                }
            }
            next = child_or_sibling(self.walker, &element, true)?;
        }
        Ok(())
    }
}

fn discover(
    uia: &IUIAutomation,
    walker: &IUIAutomationTreeWalker,
    windows: &[isize],
    hint: &str,
    is_live: &impl Fn(isize) -> bool,
    deadline: Instant,
) -> Result<Tab> {
    let mut scan = Discovery {
        walker,
        hint,
        deadline,
        remaining: MAX_NODES,
        found: None,
    };
    let mut visited = HashSet::new();
    for &hwnd in windows {
        scan.visit(0)?;
        if !visited.insert(hwnd) {
            continue;
        }
        if !is_live(hwnd) {
            return Err(Failure::Unverified);
        }
        let handle = HWND(hwnd as *mut c_void);
        let mut pid = 0;
        // SAFETY: read-only queries for a caller-supplied HWND, with a valid
        // PID out pointer. A vanished or replaced root fails verification.
        let root = unsafe {
            let thread = GetWindowThreadProcessId(handle, Some(&mut pid));
            let element = uia.ElementFromHandle(handle)?;
            if thread == 0
                || pid == 0
                || element.CurrentProcessId()? as u32 != pid
                || element.CurrentNativeWindowHandle()? != handle
            {
                return Err(Failure::Unverified);
            }
            Root {
                hwnd,
                thread,
                pid,
                element,
            }
        };
        scan.scan_children(&root, &root.element, None, 1)?;
    }
    scan.found.ok_or(Failure::Unverified)
}

fn verified_pattern(
    uia: &IUIAutomation,
    expected: &Tab,
    current: &Tab,
    hint: &str,
) -> Result<IUIAutomationSelectionItemPattern> {
    // SAFETY: read-only UIA queries on the freshly discovered chrome tab.
    unsafe {
        if expected.root.hwnd != current.root.hwnd
            || expected.root.thread != current.root.thread
            || expected.root.pid != current.root.pid
            || !uia
                .CompareElements(&expected.root.element, &current.root.element)?
                .as_bool()
            || !uia.CompareElements(&expected.strip, &current.strip)?.as_bool()
            || !uia.CompareElements(&expected.item, &current.item)?.as_bool()
            || current.strip.CurrentControlType()? != UIA_TabControlTypeId
            || current.item.CurrentControlType()? != UIA_TabItemControlTypeId
            || current.item.CurrentProcessId()? as u32 != current.root.pid
            || !current.item.CurrentIsEnabled()?.as_bool()
            || !matches_spoken_hint(&current.item.CurrentName()?.to_string(), hint)
        {
            return Err(Failure::Unverified);
        }
        let pattern: IUIAutomationSelectionItemPattern =
            current.item.GetCurrentPatternAs(UIA_SelectionItemPatternId)?;
        if !uia
            .CompareElements(&current.strip, &pattern.CurrentSelectionContainer()?)?
            .as_bool()
        {
            return Err(Failure::Unverified);
        }
        Ok(pattern)
    }
}

pub(crate) fn select_unique(
    windows: &[isize],
    hint: &str,
    is_live: impl Fn(isize) -> bool,
) -> std::result::Result<isize, String> {
    select(windows, hint, &is_live).map_err(Failure::message)
}

fn select(windows: &[isize], hint: &str, is_live: &impl Fn(isize) -> bool) -> Result<isize> {
    if windows.is_empty() || hint.is_empty() {
        return Err(Failure::Unverified);
    }
    let deadline = Instant::now() + OPERATION_TIMEOUT;
    // SAFETY: the caller initialized COM on this thread. Timeouts apply only
    // to this UIA client. Select is the only mutating operation on the browser.
    unsafe {
        let uia: IUIAutomation = CoCreateInstance(&CUIAutomation8, None, CLSCTX_INPROC_SERVER)?;
        let settings = uia.cast::<IUIAutomation2>()?;
        settings.SetConnectionTimeout(CALL_TIMEOUT_MS)?;
        settings.SetTransactionTimeout(CALL_TIMEOUT_MS)?;
        let walker = uia.RawViewWalker()?;
        let scan = || discover(&uia, &walker, windows, hint, is_live, deadline);
        let expected = scan()?;
        let hwnd = expected.root.hwnd;

        let current = scan()?;
        let pattern = verified_pattern(&uia, &expected, &current, hint)?;
        let selected = pattern.CurrentIsSelected()?.as_bool();
        if !is_live(hwnd) || Instant::now() >= deadline {
            return Err(Failure::Unverified);
        }
        if !selected {
            pattern.Select()?;
        }

        let current = scan()?;
        let pattern = verified_pattern(&uia, &expected, &current, hint)?;
        if !pattern.CurrentIsSelected()?.as_bool() || !is_live(hwnd) || Instant::now() >= deadline {
            return Err(Failure::Unverified);
        }
        Ok(hwnd)
    }
}

#[cfg(test)]
mod tests {
    use super::*;
    use windows::Win32::UI::Accessibility::{UIA_DocumentControlTypeId, UIA_ListControlTypeId};

    #[test]
    fn traversal_only_descends_through_chrome_wrappers_and_tab_strips() {
        assert!(chrome_container(UIA_PaneControlTypeId));
        for role in [
            UIA_DocumentControlTypeId,
            UIA_ListControlTypeId,
            UIA_TabItemControlTypeId,
        ] {
            assert!(!chrome_container(role));
        }
    }

    #[test]
    fn another_matching_tab_is_ambiguous_within_or_across_windows() {
        for other in [(1, 2), (2, 1)] {
            let mut found = None;
            assert_eq!(record_match(&mut found, (1, 1)), Ok(()));
            assert_eq!(record_match(&mut found, other), Err(Failure::Ambiguous));
            assert!(Failure::Ambiguous.message().starts_with("multiple visible windows"));
        }
    }

    #[test]
    fn empty_search_refuses_without_com() {
        for result in [select_unique(&[], "docs", |_| true), select_unique(&[1], "", |_| true)] {
            assert!(result.unwrap_err().starts_with("no matching spoken window"));
        }
    }
}
