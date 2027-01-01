//! Standalone diagnostic. No session, input, file output or tab selection.
pub fn run(args: &[String]) -> i32 {
    if args.iter().enumerate().any(|(i, a)| {
        !matches!(a.as_str(), "--check-monitors" | "--json" | "--capture" | "--tabs") || args[..i].contains(a)
    }) {
        eprintln!("usage: freefall-windows --check-monitors [--json] [--capture] [--tabs]");
        return 2;
    }
    #[cfg(windows)]
    {
        diagnostic::check(|flag| args.iter().any(|a| a == flag))
    }
    #[cfg(not(windows))]
    {
        eprintln!("--check-monitors requires Windows");
        3
    }
}

#[cfg(any(windows, test))]
mod diagnostic {
    use crate::topology::*;
    use std::collections::BTreeMap;

    fn quote(s: &str) -> String {
        let mut result = String::from("\"");
        for c in s.chars() {
            match c {
                '"' | '\\' => {
                    result.push('\\');
                    result.push(c);
                }
                '\0'..='\x1f' => result.push_str(&format!("\\u{:04x}", c as u32)),
                _ => result.push(c),
            }
        }
        result.push('"');
        result
    }
    fn array<T>(items: &[T], encode: impl Fn(&T) -> String) -> String {
        format!("[{}]", items.iter().map(encode).collect::<Vec<_>>().join(","))
    }
    fn strings(items: &[String]) -> String {
        array(items, |s| quote(s))
    }

    fn snapshot_json(s: &DesktopSnapshot) -> String {
        let monitors = array(&s.monitors, |m| {
            format!(
                r#"{{"id":{},"device_key":{},"gdi_index":{},"spatial":{},"aliases":{},"bounds_px":{:?},"work_area_px":{:?},"primary":{},"dpi_x":{},"dpi_y":{}}}"#,
                m.id,
                quote(&m.device_key),
                m.gdi_index.map_or("null".into(), |n| n.to_string()),
                quote(&m.spatial),
                strings(&m.aliases),
                m.bounds_px,
                m.work_area_px,
                m.primary,
                m.dpi_x,
                m.dpi_y
            )
        });
        let windows = array(&s.windows, |w| {
            let tabs = array(&w.tabs, |t| {
                format!(
                    r#"{{"tab_id":{},"index":{},"title":{},"selected":{}}}"#,
                    quote(&t.tab_id),
                    t.index,
                    quote(&t.title),
                    t.selected
                )
            });
            format!(
                r#"{{"window_id":{},"app":{},"title":{},"bounds_px":{:?},"display_id":{},"foreground":{},"minimized":{},"tabs":{},"tabs_complete":{}}}"#,
                quote(&w.window_id),
                quote(&w.app),
                quote(&w.title),
                w.bounds_px,
                w.display_id,
                w.foreground,
                w.minimized,
                tabs,
                w.tabs_complete
            )
        });
        format!(
            r#"{{"layout_epoch":{},"revision":{},"virtual_bounds_px":{:?},"monitors":{},"foreground_window_id":{},"windows":{}}}"#,
            s.layout_epoch,
            s.revision,
            s.virtual_bounds_px,
            monitors,
            s.foreground_window_id.as_deref().map_or("null".into(), quote),
            windows
        )
    }

    fn duplicates(s: &DesktopSnapshot, tabs: bool) -> String {
        let mut groups: BTreeMap<String, Vec<String>> = BTreeMap::new();
        for w in &s.windows {
            let mut add = |title: &str, tab: Option<&TabInfo>| {
                if title.trim().is_empty() {
                    return;
                }
                let key = title.trim().to_lowercase();
                groups.entry(key).or_default().push(format!(
                    r#"{{"display_id":{},"window_id":{},"tab_id":{}}}"#,
                    w.display_id,
                    quote(&w.window_id),
                    tab.map_or("null".into(), |t| quote(&t.tab_id))
                ));
            };
            if tabs {
                for t in &w.tabs {
                    add(&t.title, Some(t))
                }
            } else {
                add(&w.title, None)
            }
        }
        let entries: Vec<_> = groups
            .into_iter()
            .filter(|(_, g)| g.len() > 1)
            .map(|(title, g)| format!(r#"{{"title":{},"matches":[{}]}}"#, quote(&title), g.join(",")))
            .collect();
        format!("[{}]", entries.join(","))
    }

    #[cfg(windows)]
    pub(super) fn check(flag: impl Fn(&str) -> bool) -> i32 {
        use crate::win;
        let start = std::time::Instant::now();
        let mut snapshot = DesktopSnapshot::default();
        let mut errors = Vec::new();
        let mut warnings = Vec::new();
        let mut checks = BTreeMap::new();
        let mut incomplete = false;
        if let Err(e) = win::init().and_then(|_| win::topology::refresh(&mut snapshot)) {
            errors.push(e)
        }
        let ms = &snapshot.monitors;
        let topology = errors.is_empty() && ms.iter().all(|m| m.dpi_x > 0 && m.dpi_y > 0);
        let dpi = win::topology::dpi_aware();
        let coordinates = check_coordinates(ms);
        for (name, ok) in [
            ("topology", topology),
            ("dpi_awareness", dpi),
            ("coordinate_roundtrip", coordinates),
        ] {
            checks.insert(name, ok);
            if !ok {
                errors.push(format!("{name} failed"))
            }
        }
        if flag("--capture") {
            let mut ok = !ms.is_empty();
            for m in ms {
                match win::capture::WinCapture::check_monitor(m) {
                    Ok(true) => (),
                    Ok(false) => {
                        errors.push(format!("display {} frame dimensions or layout changed", m.id));
                        ok = false;
                    }
                    Err(e) => {
                        warnings.push(format!("display {} capture unavailable: {e}", m.id));
                        ok = false;
                        incomplete = true;
                    }
                }
            }
            checks.insert("capture", ok);
        }
        if flag("--tabs") {
            let mut ok = true;
            for w in &mut snapshot.windows {
                if w.minimized
                    || !matches!(
                        w.app.to_ascii_lowercase().as_str(),
                        "brave" | "chrome" | "msedge" | "firefox" | "opera" | "vivaldi"
                    )
                {
                    continue;
                }
                match win::browser_tabs::list_tabs(&w.window_id) {
                    Ok(tabs) => {
                        w.tabs = tabs;
                        w.tabs_complete = true;
                    }
                    Err(e) => {
                        ok = false;
                        incomplete = true;
                        warnings.push(format!("{}: {e}", w.window_id));
                    }
                }
            }
            checks.insert("tabs", ok);
        }
        if win::topology::layout() != *ms {
            errors.push("monitor layout changed during checks".into());
            checks.insert("topology", false);
        }
        let windows = duplicates(&snapshot, false);
        let tabs = duplicates(&snapshot, true);
        let elapsed = start.elapsed().as_millis();
        if flag("--json") {
            let fields = checks
                .iter()
                .map(|(name, ok)| format!("{}:{ok}", quote(name)))
                .collect::<Vec<_>>()
                .join(",");
            println!(
                r#"{{"schema_version":1,"snapshot":{},"duplicates":{{"windows":{windows},"tabs":{tabs}}},"checks":{{{fields}}},"warnings":{},"errors":{},"elapsed_ms":{elapsed}}}"#,
                snapshot_json(&snapshot),
                strings(&warnings),
                strings(&errors)
            );
        } else {
            println!(
                "Desktop {:?}, {} windows, {elapsed} ms",
                snapshot.virtual_bounds_px,
                snapshot.windows.len()
            );
            for m in ms {
                println!(
                    "Display {} ({}, {}) {:?}, {}x{} DPI",
                    m.id, m.device_key, m.spatial, m.bounds_px, m.dpi_x, m.dpi_y
                );
            }
            for (name, ok) in checks {
                println!("{name} {}", if ok { "passed" } else { "failed or incomplete" })
            }
            println!("Duplicate windows {windows}\nDuplicate tabs {tabs}");
            for msg in warnings.iter().chain(&errors) {
                println!("{msg}")
            }
        }
        if !errors.is_empty() {
            1
        } else if incomplete {
            3
        } else {
            0
        }
    }

    #[test]
    fn duplicate_tabs_and_escaped_titles() {
        let mut s = DesktopSnapshot::default();
        for id in 1..=2 {
            s.windows.push(WindowInfo {
                display_id: id,
                window_id: id.to_string(),
                title: "A\"\n".into(),
                tabs: vec![TabInfo {
                    title: "Excalidraw Whiteboard".into(),
                    ..Default::default()
                }],
                ..Default::default()
            });
        }
        assert!(duplicates(&s, true).contains("excalidraw whiteboard"));
        assert!(duplicates(&s, false).contains(r#""display_id":2"#));
        assert!(snapshot_json(&s).contains(r#"A\"\u000a"#));
    }
}
