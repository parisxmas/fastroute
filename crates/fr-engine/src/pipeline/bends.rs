//! fastroute extension `router.max_bend_angle` (not in Freerouting).
//!
//! With the 45 degree angle restriction every trace segment runs in a multiple of 45 degree,
//! but a corner may still turn by 90 degree. The tightener smoothens such corners only inside a
//! single trace and only in the area the optimizer happens to touch. Where two traces meet end
//! to end the corner stays as routed; most of these joints are neck-down steps, where a trace
//! changes its width next to a pin, so the two traces cannot simply be combined.
//!
//! This stage runs after the optimizer:
//! 1. traces meeting end to end with the same net, layer and width are combined;
//! 2. the clearance checked 45 degree tightener runs over the whole board, which chamfers the
//!    90 degree corners inside traces;
//! 3. the remaining 90 degree joints of two traces are chamfered directly: the joint moves back
//!    onto the first trace by `k`, and the second trace starts with a 45 degree segment to the
//!    point `k` along its old first segment. The new segment gets the second trace's width and is
//!    clearance checked; if it does not fit, shorter chamfers are tried.
//!
//! Corners that cannot be chamfered without a clearance violation stay. Corners at pins and
//! vias are not touched or counted (they lie inside the copper of the pad or via).

use fr_geom::{Direction, FloatPoint, IntPoint, Line, Point, Polyline};

use crate::board::item::ItemKey;
use crate::board::optimize::tracked::{TLine, TPolyline};
use crate::board::routing_board::RoutingBoard;
use crate::board::DEFAULT_TREE;
use crate::datastructures::StopToken;
use crate::ids::{AngleRestriction, FixedState};

/// Corners turning by more than the limit plus this tolerance count as too sharp.
const ANGLE_TOLERANCE_DEG: f64 = 0.5;
/// Wall clock limit of the whole-board tightening (the stop token still ends it earlier).
const TIGHTEN_TIME_LIMIT_MS: i32 = 120_000;
/// Preferred chamfer leg in trace half widths.
const CHAMFER_LEG_HALF_WIDTHS: i64 = 3;
/// Rounds of the joint chamfering (a chamfer can expose another joint of the same trace).
const MAX_JOINT_ROUNDS: usize = 4;

/// Counts of corners turning by more than the limit.
#[derive(Clone, Copy, Debug, Default, PartialEq, Eq)]
pub struct SharpBends {
    /// Corners inside a trace.
    pub inside: usize,
    /// Free joints where exactly two traces meet end to end.
    pub joints: usize,
}

impl SharpBends {
    pub fn total(&self) -> usize {
        self.inside + self.joints
    }
}

/// Direction change at `b` in degree (0 = straight on, 90 = right angle, 180 = reversal).
fn turn_deg(a: &FloatPoint, b: &FloatPoint, c: &FloatPoint) -> Option<f64> {
    let (x1, y1) = (b.x - a.x, b.y - a.y);
    let (x2, y2) = (c.x - b.x, c.y - b.y);
    let (l1, l2) = ((x1 * x1 + y1 * y1).sqrt(), (x2 * x2 + y2 * y2).sqrt());
    if l1 < 1.0 || l2 < 1.0 {
        return None;
    }
    let cos = ((x1 * x2 + y1 * y2) / (l1 * l2)).clamp(-1.0, 1.0);
    Some(cos.acos().to_degrees())
}

/// The corner next to the end of `key` that lies at `corner` (`None` if it does not end there).
fn neighbour_of_end(board: &RoutingBoard, key: ItemKey, corner: &FloatPoint) -> Option<FloatPoint> {
    let p = board.item(key).trace().polyline();
    let n = p.corner_count();
    if n < 2 {
        return None;
    }
    if p.corner(0).to_float() == *corner {
        Some(p.corner(1).to_float())
    } else if p.corner(n - 1).to_float() == *corner {
        Some(p.corner(n - 2).to_float())
    } else {
        None
    }
}

/// The trace meeting `key` end to end at its start (`at_start`) or end: the only contact there,
/// a trace on the same layer. `None` at pins, vias, T-joints and open ends.
fn joint_partner(board: &RoutingBoard, key: ItemKey, at_start: bool) -> Option<ItemKey> {
    let contacts = if at_start { board.trace_start_contacts(key) } else { board.trace_end_contacts(key) };
    if contacts.len() != 1 {
        return None;
    }
    let other = contacts.iter().next()?;
    let o = board.item(other);
    (o.is_trace() && o.trace().layer() == board.item(key).trace().layer()).then_some(other)
}

/// True if the corner `inner -> end -> other_inner` is visible: both legs are longer than the
/// wider half width (otherwise the corner lies inside the copper of the other leg).
fn joint_visible(board: &RoutingBoard, a: ItemKey, b: ItemKey, inner: &FloatPoint, end: &FloatPoint, other_inner: &FloatPoint) -> bool {
    let hw = board.item(a).trace().half_width().max(board.item(b).trace().half_width()) as f64;
    let l1 = ((inner.x - end.x).powi(2) + (inner.y - end.y).powi(2)).sqrt();
    let l2 = ((other_inner.x - end.x).powi(2) + (other_inner.y - end.y).powi(2)).sqrt();
    l1 > hw && l2 > hw
}

/// Counts the corners of all traces turning by more than `max_deg`.
pub fn count_sharp_bends(board: &RoutingBoard, max_deg: f64) -> SharpBends {
    let limit = max_deg + ANGLE_TOLERANCE_DEG;
    let mut result = SharpBends::default();
    let mut joint_ends = 0usize;
    for key in board.get_traces() {
        let p = board.item(key).trace().polyline();
        let n = p.corner_count();
        for i in 1..n - 1 {
            let (a, b, c) = (p.corner(i - 1).to_float(), p.corner(i).to_float(), p.corner(i + 1).to_float());
            if turn_deg(&a, &b, &c).is_some_and(|t| t > limit) {
                result.inside += 1;
            }
        }
        if n < 2 {
            continue;
        }
        for at_start in [true, false] {
            let Some(other) = joint_partner(board, key, at_start) else { continue };
            let (end, inner) = if at_start {
                (p.corner(0).to_float(), p.corner(1).to_float())
            } else {
                (p.corner(n - 1).to_float(), p.corner(n - 2).to_float())
            };
            let Some(other_inner) = neighbour_of_end(board, other, &end) else { continue };
            if turn_deg(&inner, &end, &other_inner).is_some_and(|t| t > limit) && joint_visible(board, key, other, &inner, &end, &other_inner) {
                joint_ends += 1;
            }
        }
    }
    // every joint was seen from both of its traces
    result.joints = joint_ends / 2;
    result
}

/// The corners of a trace.
fn corners(board: &RoutingBoard, key: ItemKey) -> Vec<Point> {
    let p = board.item(key).trace().polyline();
    (0..p.corner_count()).map(|i| p.corner(i)).collect()
}

/// `p` on the integer board grid: rational corners (intersections of two diagonal lines) are
/// rounded. Only used for the geometry of a chamfer; untouched corners keep their exact value,
/// so the contacts at the other trace ends stay intact.
fn rounded(p: &Point) -> Option<IntPoint> {
    p.to_int_point().or_else(|| {
        let f = p.to_float();
        (f.x.is_finite() && f.y.is_finite()).then(|| IntPoint::new(f.x.round() as i32, f.y.round() as i32))
    })
}

/// Unit step (components in -1..=1) and step count of the segment `from -> to`, if it runs in a
/// multiple of 45 degree (within a few board units: corners of diagonal lines are rational).
fn step45(from: &FloatPoint, to: &FloatPoint) -> Option<((i64, i64), i64)> {
    const TOL: f64 = 2.0;
    let (dx, dy) = (to.x - from.x, to.y - from.y);
    let (ax, ay) = (dx.abs(), dy.abs());
    if ax.max(ay) < 1.0 {
        return None;
    }
    let sig = |v: f64| if v > 0.0 { 1 } else { -1 };
    let step = if ay <= TOL {
        (sig(dx), 0)
    } else if ax <= TOL {
        (0, sig(dy))
    } else if (ax - ay).abs() <= TOL {
        (sig(dx), sig(dy))
    } else {
        return None;
    };
    Some((step, ax.max(ay).floor() as i64))
}

fn offset(p: &IntPoint, step: (i64, i64), k: i64) -> IntPoint {
    IntPoint::new((p.x as i64 + step.0 * k) as i32, (p.y as i64 + step.1 * k) as i32)
}

/// The polyline lines of a trace.
fn trace_tpolyline(board: &RoutingBoard, key: ItemKey) -> TPolyline {
    board.item(key).trace().tpolyline()
}

/// The end cap line at `end` of a polyline whose neighbour corner lies towards `towards`
/// (perpendicular to the segment, as `Polyline::from_points` builds it).
fn cap_line(end: IntPoint, towards: IntPoint) -> Option<TLine> {
    let dir = Direction::get_instance_from_points(&Point::Int(end), &Point::Int(towards))?;
    Some(TLine::fresh(Line::get_instance(Point::Int(end), &dir.turn_45_degree(2))))
}

/// The integer point on `line` (a 45 degree multiple running in `step`) nearest to `p`, moved by
/// `k` steps. `None` if the line is not defined by an integer point.
fn point_on_line(line: &Line, step: (i64, i64), p: &FloatPoint, k: i64) -> Option<IntPoint> {
    let base = line.a.to_int_point()?;
    let norm = (step.0 * step.0 + step.1 * step.1) as f64;
    let t = (((p.x - base.x as f64) * step.0 as f64 + (p.y - base.y as f64) * step.1 as f64) / norm).round() as i64;
    Some(offset(&base, step, t + k))
}

/// Chamfers the 90 degree joint at the end of `a` (`a_at_start`: at its start) where `b` starts or
/// ends: `a` is shortened to end at `q`, `b` starts at `q` with a 45 degree segment to `r` on its
/// old first segment. Both points lie exactly on the old segment lines; all other lines of the
/// two traces are kept, so their far ends and contacts do not change. Returns true if the board
/// was changed.
fn chamfer_joint(board: &mut RoutingBoard, a: ItemKey, a_at_start: bool, b: ItemKey) -> bool {
    for k in [a, b] {
        let item = board.item(k);
        if item.fixed_state() >= FixedState::UserFixed || !item.nets_normal() {
            return false;
        }
    }
    let (ta, tb) = (trace_tpolyline(board, a), trace_tpolyline(board, b));
    let (na, nb) = (ta.len(), tb.len());
    if na < 3 || nb < 3 {
        return false;
    }
    let pa = &ta.polyline;
    let pb = &tb.polyline;
    let joint_exact = if a_at_start { pa.first_corner() } else { pa.last_corner() };
    let b_at_start = pb.first_corner() == joint_exact;
    if !b_at_start && pb.last_corner() != joint_exact {
        return false;
    }
    let a_far = if a_at_start { pa.corner(1) } else { pa.corner(pa.corner_count() - 2) };
    let b_next = if b_at_start { pb.corner(1) } else { pb.corner(pb.corner_count() - 2) };
    let Some(joint) = rounded(&joint_exact) else { return false };
    let joint_f = joint_exact.to_float();
    let Some((step_a, len_a)) = step45(&a_far.to_float(), &joint_f) else {
        log::debug!("chamfer at {joint:?}: first segment is not a 45 degree multiple");
        return false;
    };
    let Some((step_b, len_b)) = step45(&joint_f, &b_next.to_float()) else {
        log::debug!("chamfer at {joint:?}: second segment is not a 45 degree multiple");
        return false;
    };
    // a 90 degree turn between two axis parallel or two diagonal segments
    if step_a.0 * step_b.0 + step_a.1 * step_b.1 != 0 {
        return false;
    }
    let seg_a = if a_at_start { ta.tline(1) } else { ta.tline(na - 2) };
    let seg_b = if b_at_start { tb.tline(1) } else { tb.tline(nb - 2) };
    let diagonal = step_a.0 != 0 && step_a.1 != 0;
    let (layer, half_b, nets, cl) = {
        let item = board.item(b);
        let t = item.trace();
        (t.layer(), t.half_width(), item.net_numbers().to_vec(), item.clearance_class())
    };
    let half_a = board.item(a).trace().half_width();
    let check_half = half_b + board.clearance_compensation_value(DEFAULT_TREE, cl, layer);
    let contact_pins = board.touching_pins_at_end_corners(b);
    // leg length in steps (a diagonal step is sqrt(2) long); keep a piece of both old segments
    let leg = CHAMFER_LEG_HALF_WIDTHS * half_a.max(half_b) as i64;
    let mut k = if diagonal { (leg as f64 / std::f64::consts::SQRT_2) as i64 } else { leg };
    k = k.min(len_a - 2).min(len_b - 2);
    let min_k = (half_b as i64 / 2).max(1);
    let (far_a_end, far_b_end) = (
        if a_at_start { pa.last_corner() } else { pa.first_corner() },
        if b_at_start { pb.last_corner() } else { pb.first_corner() },
    );
    while k >= min_k {
        let (Some(q), Some(r)) = (point_on_line(&seg_a.line, step_a, &joint_f, -k), point_on_line(&seg_b.line, step_b, &joint_f, k)) else {
            return false;
        };
        let fits = q != r
            && Polyline::from_points(&[Point::Int(q), Point::Int(r)])
                .offset_shape(check_half, 0)
                .is_some_and(|shape| board.check_trace_shape(&shape, layer, &nets, cl, Some(&contact_pins)));
        if fits {
            let back = offset(&q, (-step_a.0, -step_a.1), 1);
            let (Some(cap_a), Some(cap_b)) = (cap_line(q, back), cap_line(q, r)) else { return false };
            let mut lines_a: Vec<TLine> = if a_at_start {
                let mut v = vec![cap_a];
                v.extend(ta.tlines_range(1..na));
                v
            } else {
                let mut v = ta.tlines_range(0..na - 1);
                v.push(cap_a);
                v
            };
            let mut lines_b: Vec<TLine> = if b_at_start {
                let mut v = vec![cap_b, TLine::fresh(Line::new(Point::Int(q), Point::Int(r))), seg_b.clone()];
                v.extend(tb.tlines_range(2..nb));
                v
            } else {
                let mut v = tb.tlines_range(0..nb - 1);
                v.push(TLine::fresh(Line::new(Point::Int(r), Point::Int(q))));
                v.push(cap_b);
                v
            };
            let new_a = TPolyline::from_lines(&mut lines_a);
            let new_b = TPolyline::from_lines(&mut lines_b);
            let qp = Point::Int(q);
            let (a_joint, a_far_end) = if a_at_start {
                (new_a.polyline.first_corner(), new_a.polyline.last_corner())
            } else {
                (new_a.polyline.last_corner(), new_a.polyline.first_corner())
            };
            let (b_joint, b_far_end) = if b_at_start {
                (new_b.polyline.first_corner(), new_b.polyline.last_corner())
            } else {
                (new_b.polyline.last_corner(), new_b.polyline.first_corner())
            };
            // the two traces must still meet at q, and their far ends must not move
            if new_a.len() < 3 || new_b.len() < 3 || a_joint != qp || b_joint != qp || a_far_end != far_a_end || b_far_end != far_b_end {
                log::debug!(
                    "chamfer at {joint:?} rejected: joint {} {}, far ends {} {}",
                    a_joint == qp,
                    b_joint == qp,
                    a_far_end == far_a_end,
                    b_far_end == far_b_end
                );
                return false;
            }
            board.change_trace_tracked(a, new_a);
            board.change_trace_tracked(b, new_b);
            return true;
        }
        k /= 2;
    }
    log::debug!("chamfer at {joint:?}: no clearance for a chamfer (legs {len_a}/{len_b}, half widths {half_a}/{half_b})");
    false
}

/// Chamfers the 90 degree joints of two traces. Returns the number of chamfers.
fn chamfer_joints(board: &mut RoutingBoard, max_deg: f64, stop: &StopToken) -> usize {
    let limit = max_deg + ANGLE_TOLERANCE_DEG;
    let mut done = 0;
    for _ in 0..MAX_JOINT_ROUNDS {
        let mut changed = false;
        for key in board.get_traces() {
            if stop.is_stop_requested() {
                return done;
            }
            for at_start in [true, false] {
                if !board.item(key).is_on_board() {
                    break;
                }
                let Some(other) = joint_partner(board, key, at_start) else { continue };
                let p = board.item(key).trace().polyline();
                let n = p.corner_count();
                if n < 2 {
                    continue;
                }
                let (end, inner) = if at_start {
                    (p.corner(0).to_float(), p.corner(1).to_float())
                } else {
                    (p.corner(n - 1).to_float(), p.corner(n - 2).to_float())
                };
                let Some(other_inner) = neighbour_of_end(board, other, &end) else { continue };
                if !turn_deg(&inner, &end, &other_inner).is_some_and(|t| t > limit) || !joint_visible(board, key, other, &inner, &end, &other_inner) {
                    continue;
                }
                // the narrower trace takes the chamfer segment
                let narrower_is_other = board.item(other).trace().half_width() <= board.item(key).trace().half_width();
                let ok = if narrower_is_other {
                    chamfer_joint(board, key, at_start, other)
                } else {
                    let other_at_start = board.item(other).first_corner().to_float() == end;
                    chamfer_joint(board, other, other_at_start, key)
                };
                if ok {
                    done += 1;
                    changed = true;
                }
            }
        }
        if !changed {
            break;
        }
    }
    done
}

/// Runs the bend limiting stage. Only the 45 degree limit with the 45 degree angle restriction
/// is supported; other combinations are reported and skipped.
pub fn limit_bends(board: &mut RoutingBoard, max_deg: f64, accuracy: i32, stop: &StopToken) {
    if board.rules.get_trace_angle_restriction() != AngleRestriction::FortyfiveDegree {
        log::warn!("router.max_bend_angle needs the 45 degree angle restriction (snap_angle fortyfive_degree); skipped.");
        return;
    }
    if max_deg < 45.0 {
        log::warn!("router.max_bend_angle={max_deg}: with 45 degree routing the smallest possible bend is 45 degree; using 45.");
    }
    let max_deg = max_deg.max(45.0);
    let before = count_sharp_bends(board, max_deg);
    if before.total() == 0 {
        log::info!("Bends: no corner sharper than {max_deg} degree.");
        return;
    }
    // 1. join traces meeting end to end (nothing else at the joint, same net/layer/width)
    board.combine_traces(-1);
    // 2. clearance checked 45 degree tightening of the whole board
    board.mark_all_changed_area();
    board.opt_changed_area(&[], None, accuracy, None, Some(stop), TIGHTEN_TIME_LIMIT_MS);
    // 3. chamfer the remaining joints of two traces
    let chamfered = chamfer_joints(board, max_deg, stop);
    let after = count_sharp_bends(board, max_deg);
    if log::log_enabled!(log::Level::Debug) {
        log_sharp_joints(board, max_deg);
    }
    log::info!(
        "Bends sharper than {max_deg} degree: {} -> {} ({chamfered} joints chamfered; left: {} inside traces, {} at trace joints; corners at pins and vias are not counted).",
        before.total(),
        after.total(),
        after.inside,
        after.joints
    );
}

/// Debug output: the corners and joints still turning by more than `max_deg`.
fn log_sharp_joints(board: &RoutingBoard, max_deg: f64) {
    let limit = max_deg + ANGLE_TOLERANCE_DEG;
    for key in board.get_traces() {
        let p = board.item(key).trace().polyline();
        let n = p.corner_count();
        for i in 1..n - 1 {
            let (a, b, c) = (p.corner(i - 1).to_float(), p.corner(i).to_float(), p.corner(i + 1).to_float());
            if let Some(t) = turn_deg(&a, &b, &c).filter(|t| *t > limit) {
                log::debug!(
                    "sharp corner {t:.0} deg at ({:.0}, {:.0}) layer {}: half width {}, segment lengths {:.0}/{:.0}, corner {i} of {n}",
                    b.x, b.y, board.item(key).trace().layer(), board.item(key).trace().half_width(),
                    ((a.x - b.x).powi(2) + (a.y - b.y).powi(2)).sqrt(), ((c.x - b.x).powi(2) + (c.y - b.y).powi(2)).sqrt()
                );
            }
        }
        if n < 2 {
            continue;
        }
        for at_start in [true, false] {
            let Some(other) = joint_partner(board, key, at_start) else { continue };
            let (end, inner) = if at_start {
                (p.corner(0).to_float(), p.corner(1).to_float())
            } else {
                (p.corner(n - 1).to_float(), p.corner(n - 2).to_float())
            };
            let Some(other_inner) = neighbour_of_end(board, other, &end) else { continue };
            if let Some(t) = turn_deg(&inner, &end, &other_inner).filter(|t| *t > limit && joint_visible(board, key, other, &inner, &end, &other_inner)) {
                let (a, o) = (board.item(key), board.item(other));
                log::debug!(
                    "sharp joint {t:.0} deg at ({:.0}, {:.0}) layer {}: half widths {}/{}, segment lengths {:.0}/{:.0}, fixed {:?}/{:?}, int corners {}/{}",
                    end.x, end.y, a.trace().layer(), a.trace().half_width(), o.trace().half_width(),
                    ((inner.x - end.x).powi(2) + (inner.y - end.y).powi(2)).sqrt(),
                    ((other_inner.x - end.x).powi(2) + (other_inner.y - end.y).powi(2)).sqrt(),
                    a.fixed_state(), o.fixed_state(),
                    corners(board, key).iter().all(Point::is_int_point), corners(board, other).iter().all(Point::is_int_point)
                );
            }
        }
    }
}
