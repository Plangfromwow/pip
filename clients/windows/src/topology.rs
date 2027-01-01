//! Physical desktop geometry. DPI is metadata, never a coordinate multiplier.
#[derive(Clone, Debug, Default, PartialEq, Eq)]
pub struct MonitorInfo {
    pub id: u32,
    pub device_key: String,
    pub gdi_index: Option<u32>,
    pub spatial: String,
    pub aliases: Vec<String>,
    pub bounds_px: [i32; 4],
    pub work_area_px: [i32; 4],
    pub primary: bool,
    pub dpi_x: u32,
    pub dpi_y: u32,
}
#[derive(Clone, Debug, Default, PartialEq, Eq)]
pub struct TabInfo {
    pub tab_id: String,
    pub index: usize,
    pub title: String,
    pub selected: bool,
}
#[derive(Clone, Debug, Default, PartialEq, Eq)]
pub struct WindowInfo {
    pub window_id: String,
    pub app: String,
    pub title: String,
    pub bounds_px: [i32; 4],
    pub display_id: u32,
    pub foreground: bool,
    pub minimized: bool,
    pub tabs: Vec<TabInfo>,
    pub tabs_complete: bool,
}
#[derive(Clone, Debug, Default, PartialEq, Eq)]
pub struct DesktopSnapshot {
    pub layout_epoch: u64,
    pub revision: u64,
    pub virtual_bounds_px: [i32; 4],
    pub monitors: Vec<MonitorInfo>,
    pub foreground_window_id: Option<String>,
    pub windows: Vec<WindowInfo>,
}

pub enum DisplayKey<'a> {
    Alias(&'a str),
    Gdi(u32),
    Id(u32),
}
pub fn resolve<'a>(ms: &'a [MonitorInfo], key: DisplayKey<'_>) -> Option<&'a MonitorInfo> {
    let mut matches = ms.iter().filter(|m| match key {
        DisplayKey::Alias(s) => m.aliases.iter().any(|a| a.eq_ignore_ascii_case(s)),
        DisplayKey::Gdi(n) => m.gdi_index == Some(n),
        DisplayKey::Id(n) => m.id == n,
    });
    let first = matches.next()?;
    matches.next().is_none().then_some(first)
}

pub fn normalize(ms: &mut [MonitorInfo]) {
    ms.sort_by(|a, b| {
        let key = |m: &MonitorInfo| (!m.primary, m.bounds_px[0], m.bounds_px[1]);
        key(a).cmp(&key(b)).then(a.device_key.cmp(&b.device_key))
    });
    // Twice the center preserves half-pixels. Rank along the widest axis,
    // so a small vertical offset doesn't make a horizontal neighbor "top".
    let centers: Vec<_> = ms
        .iter()
        .map(|m| {
            let [x, y, w, h] = m.bounds_px.map(i64::from);
            [2 * x + w, 2 * y + h]
        })
        .collect();
    let spread = |axis: usize| {
        let it = centers.iter().map(|c| c[axis]);
        it.clone().max().unwrap_or(0) - it.min().unwrap_or(0)
    };
    let axis = usize::from(spread(1) > spread(0));
    // Include the other axis only when at least two screens do not overlap
    // along it. Never break a genuine directional tie by enumeration order.
    let separated = |axis: usize| {
        let starts = ms.iter().map(|m| i64::from(m.bounds_px[axis]));
        let ends = ms
            .iter()
            .map(|m| i64::from(m.bounds_px[axis]) + i64::from(m.bounds_px[axis + 2]));
        starts.max().unwrap_or(0) >= ends.min().unwrap_or(1)
    };
    let two_axes = separated(1 - axis);
    for (i, m) in ms.iter_mut().enumerate() {
        m.id = i as u32 + 1;
        m.aliases.clear();
        if m.primary {
            m.aliases.extend(["main".into(), "primary".into()]);
        }
        let mut labels = Vec::new();
        let mut median = true;
        for d in [axis, 1 - axis] {
            if d != axis && !two_axes {
                continue;
            }
            let before = centers.iter().filter(|c| c[d] < centers[i][d]).count();
            let after = centers.iter().filter(|c| c[d] > centers[i][d]).count();
            median &= before == after;
            let (first, last) = if d == 0 { ("left", "right") } else { ("top", "bottom") };
            if before == 0 && after > 0 {
                labels.push(first)
            }
            if after == 0 && before > 0 {
                labels.push(last)
            }
        }
        if median {
            labels.push("center")
        }
        m.spatial = if labels.is_empty() {
            format!("display-{}", m.id)
        } else {
            labels.join("-")
        };
        m.aliases.extend(labels.iter().map(|s| s.to_string()));
        if !m.aliases.contains(&m.spatial) {
            m.aliases.push(m.spatial.clone());
        }
        if median {
            m.aliases.push("middle".into());
        }
    }
}

pub fn virtual_bounds(ms: &[MonitorInfo]) -> Option<[i32; 4]> {
    let mut lo = [i32::MAX; 2];
    let mut hi = [i32::MIN; 2];
    for m in ms {
        let b = m.bounds_px;
        for i in 0..2 {
            if b[i + 2] <= 0 {
                return None;
            }
            lo[i] = lo[i].min(b[i]);
            hi[i] = hi[i].max(b[i].checked_add(b[i + 2])?);
        }
    }
    Some([lo[0], lo[1], hi[0].checked_sub(lo[0])?, hi[1].checked_sub(lo[1])?])
}

impl DesktopSnapshot {
    pub fn update_layout(&mut self, mut ms: Vec<MonitorInfo>) -> Result<(), String> {
        normalize(&mut ms);
        let bounds = virtual_bounds(&ms).ok_or("invalid or empty desktop")?;
        if ms.iter().filter(|m| m.primary).count() != 1 {
            return Err("expected one primary monitor".into());
        }
        if self.monitors != ms {
            self.layout_epoch += 1;
            self.monitors = ms;
            self.virtual_bounds_px = bounds;
            self.windows.clear();
            self.foreground_window_id = None;
        }
        self.revision += 1;
        Ok(())
    }
}

pub fn dominant(ms: &[MonitorInfo], rect: [i32; 4]) -> Option<&MonitorInfo> {
    let r = rect.map(i64::from);
    ms.iter()
        .filter_map(|m| {
            let b = m.bounds_px.map(i64::from);
            let overlap = |i: usize| (r[i] + r[i + 2]).min(b[i] + b[i + 2]) - r[i].max(b[i]);
            let (w, h) = (overlap(0), overlap(1));
            (w > 0 && h > 0).then_some((w * h, m))
        })
        .max_by_key(|(area, m)| (*area, std::cmp::Reverse(m.id)))
        .map(|(_, m)| m)
}

pub fn roundtrip(ms: &[MonitorInfo], id: u32, frame: [i32; 2]) -> Option<[i32; 2]> {
    let b = resolve(ms, DisplayKey::Id(id))?.bounds_px;
    let v = virtual_bounds(ms)?;
    let mut global = [0; 2];
    for i in 0..2 {
        if !(0..b[i + 2]).contains(&frame[i]) {
            return None;
        }
        let p = b[i].checked_add(frame[i])?;
        let abs = crate::keys::absolute(p.into(), v[i], v[i + 2]).ok()?;
        let decoded = i64::from(v[i]) + i64::from(abs) * i64::from(v[i + 2]) / 65536;
        if decoded != i64::from(p) {
            return None;
        }
        global[i] = p;
    }
    Some(global)
}

pub fn check_coordinates(ms: &[MonitorInfo]) -> bool {
    !ms.is_empty()
        && ms.iter().all(|m| {
            let [_, _, w, h] = m.bounds_px;
            w > 0
                && h > 0
                && [0, w / 2, w - 1].into_iter().all(|x| {
                    [0, h / 2, h - 1]
                        .into_iter()
                        .all(|y| roundtrip(ms, m.id, [x, y]).is_some())
                })
        })
}

#[cfg(test)]
mod tests {
    use super::*;
    fn layout() -> Vec<MonitorInfo> {
        let mut ms: Vec<_> = [[0, 0, 2560, 1440], [-1920, 190, 1920, 1080], [2560, 190, 1920, 1080]]
            .into_iter()
            .enumerate()
            .map(|(i, b)| MonitorInfo {
                bounds_px: b,
                primary: i == 0,
                gdi_index: Some([3, 1, 2][i]),
                dpi_x: 96,
                dpi_y: 96,
                ..Default::default()
            })
            .collect();
        normalize(&mut ms);
        ms
    }
    #[test]
    fn jacob_three_monitor_layout() {
        let ms = layout();
        assert_eq!(virtual_bounds(&ms), Some([-1920, 0, 6400, 1440]));
        for (a, id) in [("main", 1), ("middle", 1), ("center", 1), ("left", 2), ("right", 3)] {
            assert_eq!(resolve(&ms, DisplayKey::Alias(a)).unwrap().id, id);
        }
    }
    #[test]
    fn enumeration_shuffle_stable() {
        let mut ms = layout();
        ms.reverse();
        normalize(&mut ms);
        assert_eq!(ms, layout())
    }
    #[test]
    fn gdi_number_differs_from_internal_id() {
        assert_eq!(resolve(&layout(), DisplayKey::Gdi(1)).unwrap().id, 2)
    }
    #[test]
    fn stacked_and_offset_monitors() {
        let mut ms = layout();
        ms.pop();
        ms[1].bounds_px = [100, -1080, 1920, 1080];
        normalize(&mut ms);
        assert_eq!(ms[1].spatial, "top");
        assert_eq!(ms[0].spatial, "bottom");
        ms.pop();
        normalize(&mut ms);
        assert_eq!(ms[0].spatial, "center")
    }
    #[test]
    fn stacked_neighbors_do_not_invent_a_unique_left() {
        let mut ms = layout();
        ms[1].bounds_px = [-1920, 0, 1920, 720];
        ms[2].bounds_px = [-1920, 720, 1920, 720];
        normalize(&mut ms);
        assert!(resolve(&ms, DisplayKey::Alias("left")).is_none());
        assert_eq!(resolve(&ms, DisplayKey::Alias("top")).unwrap().id, 2);
        assert_eq!(resolve(&ms, DisplayKey::Alias("bottom")).unwrap().id, 3);
    }

    #[test]
    fn spanning_window_dominant_display() {
        assert_eq!(dominant(&layout(), [-400, 300, 500, 400]).unwrap().id, 2)
    }
    #[test]
    fn negative_origin_roundtrip() {
        let ms = layout();
        assert!(check_coordinates(&ms));
        assert_eq!(roundtrip(&ms, 2, [1919, 0]), Some([-1, 190]));
        assert_eq!(roundtrip(&ms, 1, [0, 190]), Some([0, 190]))
    }
    #[test]
    fn mixed_dpi_no_double_scaling() {
        let mut ms = layout();
        ms[2].dpi_x = 144;
        ms[2].dpi_y = 144;
        assert_eq!(roundtrip(&ms, 3, [100, 200]), Some([2660, 390]))
    }
    #[test]
    fn desktop_gap_rejected() {
        assert!(dominant(&layout(), [-1, 0, 1, 1]).is_none());
        assert_eq!(roundtrip(&layout(), 2, [0, -190]), None)
    }
    #[test]
    fn hotplug_invalidates_layout() {
        let mut s = DesktopSnapshot::default();
        let mut ms = layout();
        s.update_layout(ms.clone()).unwrap();
        ms.reverse();
        s.update_layout(ms.clone()).unwrap();
        assert_eq!(s.layout_epoch, 1);
        ms[0].dpi_y = 144;
        s.update_layout(ms.clone()).unwrap();
        ms.remove(0);
        s.update_layout(ms).unwrap();
        assert_eq!(s.layout_epoch, 3)
    }
}
