"""Bounded online scene model. All forecasts are evaluated on future observations."""

import math
from statistics import median

from lingshu.world.forecast_evaluation import ForecastComparison as ForecastComparison
from lingshu.world.time_core import cred_blend, cred_factor
from lingshu.world.world_model import UnifiedWorldModel
from .geometry import center, iou

FORECAST_MODES = (
    "hold",
    "velocity",
    "world",
    "recent",
    "kinematic",
    "damped",
    "ego_hold",
    "ego_kinematic",
    "ensemble",
)


def _apply_camera(point, camera_motion):
    """Warp a 2D pixel coordinate by a validated prev->cur similarity matrix."""
    if not isinstance(camera_motion, dict) or not camera_motion.get("valid"):
        return [float(point[0]), float(point[1])]
    mat = camera_motion.get("matrix")
    if not isinstance(mat, (list, tuple)) or len(mat) != 6:
        return [float(point[0]), float(point[1])]
    x, y = float(point[0]), float(point[1])
    nx = mat[0] * x + mat[1] * y + mat[2]
    ny = mat[3] * x + mat[4] * y + mat[5]
    if not (math.isfinite(nx) and math.isfinite(ny)):
        return [x, y]
    return [nx, ny]


def _camera_is_moving(camera_motion):
    if not isinstance(camera_motion, dict) or not camera_motion.get("valid"):
        return False
    dx = float(camera_motion.get("dx", 0.0))
    dy = float(camera_motion.get("dy", 0.0))
    scale = float(camera_motion.get("scale", 1.0))
    rot = float(camera_motion.get("rotation_rad", 0.0))
    return (
        math.hypot(dx, dy) >= 0.75
        or abs(scale - 1.0) >= 0.008
        or abs(rot) >= 0.008
    )


def _error_radius(residuals, box, radius_scale=1.0):
    if not residuals:
        scale = radius_scale if math.isfinite(radius_scale) and radius_scale > 0 else 1.0
        return max(3.0, 0.25 * max(box[2:]) * scale)
    # Linear 90th percentile of at most 32 samples, also defined for one sample.
    ordered = sorted(residuals)
    rank = 0.9 * (len(ordered) - 1)
    lower = int(rank)
    span = ordered[math.ceil(rank)] - ordered[lower]
    return max(2.0, ordered[lower] + (rank - lower) * span)


def _appearance_distance(sig_a, sig_b):
    """Cosine distance in [0.0, 1.0] between two appearance signatures, or None if unavailable."""
    if (
        not isinstance(sig_a, (list, tuple))
        or not isinstance(sig_b, (list, tuple))
        or len(sig_a) != len(sig_b)
        or not sig_a
    ):
        return None
    dot = na = nb = 0.0
    for a, b in zip(sig_a, sig_b):
        fa, fb = float(a), float(b)
        dot += fa * fb
        na += fa * fa
        nb += fb * fb
    denom = math.sqrt(na * nb)
    if denom < 1e-9 or not math.isfinite(denom):
        return None
    sim = max(0.0, min(1.0, dot / denom))
    return 1.0 - sim


def _blend_appearance(prev_sig, cur_sig, *, retain=0.82):
    if not isinstance(cur_sig, (list, tuple)) or not cur_sig:
        return prev_sig
    if not isinstance(prev_sig, (list, tuple)) or len(prev_sig) != len(cur_sig):
        return [round(float(v), 4) for v in cur_sig]
    inc = 1.0 - retain
    blended = [cred_blend(float(a), inc * float(b), retain) for a, b in zip(prev_sig, cur_sig)]
    norm = math.sqrt(sum(v * v for v in blended))
    if norm < 1e-9 or not math.isfinite(norm):
        return [round(float(v), 4) for v in cur_sig]
    return [round(v / norm, 4) for v in blended]


def _min_cost_assign(edges, *, max_cost=2.60):
    """Deterministic globally optimal min-cost partial bipartite matching (Hungarian)."""
    if not edges:
        return {}
    tracks = sorted({ti for _, ti, _ in edges})
    dets = sorted({j for _, _, j in edges})
    t_idx = {ti: i for i, ti in enumerate(tracks)}
    d_idx = {j: k for k, j in enumerate(dets)}
    valid = {}
    for cost, ti, j in edges:
        if math.isfinite(cost) and cost < max_cost:
            key = (t_idx[ti], d_idx[j])
            if key not in valid or cost < valid[key]:
                valid[key] = float(cost)
    if not valid:
        return {}
    nt, nd = len(tracks), len(dets)
    ncols = nd + nt
    u = [0.0] * (nt + 1)
    v = [0.0] * (ncols + 1)
    p = [0] * (ncols + 1)
    way = [0] * (ncols + 1)
    inf = 1e18
    for i in range(1, nt + 1):
        p[0] = i
        j0 = 0
        minv = [inf] * (ncols + 1)
        used = [False] * (ncols + 1)
        while True:
            used[j0] = True
            i0 = p[j0]
            delta = inf
            j1 = 0
            row_i = i0 - 1
            for j in range(1, ncols + 1):
                if not used[j]:
                    col_j = j - 1
                    if col_j < nd:
                        c = valid.get((row_i, col_j), max_cost + 1.0)
                    elif col_j == nd + row_i:
                        c = max_cost
                    else:
                        c = max_cost + 1.0
                    cur = c - u[i0] - v[j]
                    if cur < minv[j] - 1e-12:
                        minv[j] = cur
                        way[j] = j0
                    if minv[j] < delta - 1e-12:
                        delta = minv[j]
                        j1 = j
            for j in range(ncols + 1):
                if used[j]:
                    u[p[j]] += delta
                    v[j] -= delta
                else:
                    minv[j] -= delta
            j0 = j1
            if p[j0] == 0:
                break
        while True:
            j1 = way[j0]
            p[j0] = p[j1]
            j0 = j1
            if j0 == 0:
                break
    assigned = {}
    for j in range(1, nd + 1):
        if p[j] > 0:
            row_i = p[j] - 1
            col_j = j - 1
            if (row_i, col_j) in valid:
                assigned[dets[col_j]] = tracks[row_i]
    return assigned


def _association_cost(box, loc, prior_box, expected, limit, *, app_dist=None, gap=1):
    overlap = iou(box, prior_box)
    distance = math.dist(loc, expected)
    eff_limit = limit * (1.30 if (gap >= 2 and app_dist is not None and app_dist < 0.20) else 1.0)
    if overlap > 0.04 or distance < eff_limit:
        if app_dist is not None and app_dist > 0.72 and overlap < 0.35:
            return math.inf
        iou_distance = 1.0 - overlap
        base = distance / eff_limit + 0.65 * iou_distance
        if app_dist is not None:
            base += 1.25 * app_dist
        return base
    return math.inf


def _damped_rollout_steps(steps, decay_rate=0.08):
    """Cumulative exponentially damped step multiplier via time_core.cred_factor."""
    total = 0.0
    for k in range(steps):
        total += cred_factor(decay_rate, float(k))
    return total


def _clamp_point(point, width, height):
    return [
        round(max(0.0, min(maxv - 1, coord)), 5)
        for maxv, coord in zip((width, height), point)
    ]


def _depth_cue(box, width, height, prev_scale, init_scale, prev_looming, contiguous):
    """Pure-CPU uncalibrated pseudo-3D relative depth and perspective looming cues."""
    x, y, w, h = box
    area = max(1.0, float(w) * float(h))
    scale = math.sqrt(area)
    base_scale = init_scale if init_scale and init_scale > 0 else scale
    ground_contact = max(0.0, min(1.0, (y + h) / max(1.0, float(height))))
    min_dim = max(1.0, float(min(width, height)))
    size_norm = max(0.0, min(1.0, scale / min_dim))
    # Lower relative_depth means closer to camera (0.0 nearest .. 1.0 farthest).
    relative_depth = max(0.0, min(1.0, 1.0 - 0.65 * ground_contact - 0.35 * size_norm))
    if contiguous and prev_scale and prev_scale > 0:
        raw_looming = math.log(scale / prev_scale)
        looming = cred_blend(prev_looming, 0.35 * raw_looming, 0.65)
    else:
        looming = 0.0
    if looming > 0.025:
        motion_z = "approaching"
    elif looming < -0.025:
        motion_z = "receding"
    else:
        motion_z = "steady"
    return (
        {
            "relative_depth": round(relative_depth, 4),
            "ground_contact": round(ground_contact, 4),
            "scale_ratio": round(scale / base_scale, 4),
            "looming_rate": round(looming, 4),
            "depth_trend": motion_z,
            "calibrated": False,
        },
        scale,
        base_scale,
        looming,
    )


def _validate_priors(priors):
    if priors is None:
        return None
    if not isinstance(priors, dict):
        raise ValueError("校准先验必须为字典")
    clean = {}
    raw_errors = priors.get("mode_errors")
    if isinstance(raw_errors, dict):
        mode_errors = {}
        for k, v in raw_errors.items():
            if isinstance(k, str) and isinstance(v, (int, float)) and not isinstance(v, bool):
                fv = float(v)
                if math.isfinite(fv) and fv >= 0.0:
                    mode_errors[k] = round(fv, 6)
        if mode_errors:
            clean["mode_errors"] = mode_errors
    rs = priors.get("radius_scale", 1.0)
    if isinstance(rs, (int, float)) and not isinstance(rs, bool) and math.isfinite(float(rs)):
        clean["radius_scale"] = round(max(0.75, min(1.50, float(rs))), 4)
    else:
        clean["radius_scale"] = 1.0
    rec = priors.get("recommended_mode")
    if isinstance(rec, str) and rec in FORECAST_MODES:
        clean["recommended_mode"] = rec
    sessions_used = priors.get("sessions_used", 0)
    if isinstance(sessions_used, int) and not isinstance(sessions_used, bool) and sessions_used >= 0:
        clean["sessions_used"] = sessions_used
    if "source" in priors and isinstance(priors["source"], str):
        clean["source"] = priors["source"]
    return clean if clean else None


class VideoWorld:
    EPOCH = 48
    MAX_GAP = 12

    def __init__(self, width, height, state=None, *, priors=None):
        self.width, self.height = width, height
        self.units = 28.0 / max(width, height)
        self.graph = None
        self.tracks = {} if state is None else state["tracks"]
        self.next_id = 1 if state is None else state["next_id"]
        saved_priors = state.get("priors") if isinstance(state, dict) else None
        self.priors = _validate_priors(saved_priors if saved_priors is not None else priors)

    def state(self):
        out = {"tracks": self.tracks, "next_id": self.next_id}
        if self.priors is not None:
            out["priors"] = self.priors
        return out

    def project(self, number, observations):
        # Reinitialize at reproducible epoch boundaries. The full timeline lives in SQLite.
        if self.graph is None or number % self.EPOCH == 0:
            self.graph = UnifiedWorldModel(size=32, seed=1)
        graph = self.graph
        points = []
        for obs in observations:
            cx, cy = center(obs["box"])
            points.append(
                dict(
                    eid=obs["id"],
                    category=obs["label"],
                    pos=[1 + cx * self.units, 1.5, 1 + cy * self.units],
                )
            )
        graph.perceive(points, tick=number + 1, tool="video")
        # Evict old graph nodes before native relation inference; never invent a reading during a gap.
        for eid in list(graph.nodes):
            if graph.tick - graph.nodes[eid].last_seen > self.MAX_GAP:
                del graph.nodes[eid]
                graph._conditions.pop(eid, None)
        graph.verify()
        native = graph.generate()["predictions"]
        return {
            key: [
                (p["predicted"][0] - 1) / self.units,
                (p["predicted"][2] - 1) / self.units,
            ]
            for key, p in native.items()
        }

    def _latent_prediction(self, track, gap, *, camera_motion=None):
        """Bounded exponentially-damped latent rollout for an unseen track (never fabricated as observed)."""
        last = track["path"][-1]
        base_radius = track.get("radius", max(3.0, 0.25 * max(track["box"][2:])))
        ego_step = track.get("ego_step")
        if ego_step is None:
            ego_step = [track["forecast"][0] - last[1], track["forecast"][1] - last[2]]
        speed = math.hypot(ego_step[0], ego_step[1])
        latent_radius = round(base_radius + gap * max(1.5, 0.35 * speed), 4)
        if camera_motion is not None and camera_motion.get("valid"):
            prev_xy = track.get("latent_xy") if gap > 1 else last[1:3]
            if prev_xy is None:
                prev_xy = last[1:3]
            warped = _apply_camera(prev_xy, camera_motion)
            if gap <= len(track["path"]):
                factor = cred_factor(0.08, float(gap - 1))
                pred_xy = [warped[0] + factor * ego_step[0], warped[1] + factor * ego_step[1]]
            else:
                pred_xy = warped
            expected = _clamp_point(pred_xy, self.width, self.height)
            dx, dy = expected[0] - last[1], expected[1] - last[2]
            return expected, dx, dy, latent_radius
        if gap > 1 and track.get("latent_xy") is not None:
            prev_xy = track["latent_xy"]
            if gap <= len(track["path"]):
                factor = cred_factor(0.08, float(gap - 1))
                pred_xy = [prev_xy[0] + factor * ego_step[0], prev_xy[1] + factor * ego_step[1]]
            else:
                pred_xy = list(prev_xy)
            expected = _clamp_point(pred_xy, self.width, self.height)
            dx, dy = expected[0] - last[1], expected[1] - last[2]
            return expected, dx, dy, latent_radius
        steps = min(gap, len(track["path"]))
        scale = _damped_rollout_steps(steps, decay_rate=0.08)
        step_dx = track["forecast"][0] - last[1]
        step_dy = track["forecast"][1] - last[2]
        dx, dy = scale * step_dx, scale * step_dy
        expected = _clamp_point([last[1] + dx, last[2] + dy], self.width, self.height)
        return expected, dx, dy, latent_radius

    def associate(self, number, detections, *, camera_motion=None):
        edges = []
        fixed = {d["template_id"] for d in detections if d.get("template_id")}
        candidates = {}
        for j, d in enumerate(detections):
            if not d.get("template_id"):
                candidates.setdefault(d["label"], []).append(
                    (j, d["box"], center(d["box"]), d.get("appearance"))
                )
        for ti, t in self.tracks.items():
            if ti in fixed or t["label"] not in candidates:
                continue
            last = t["path"][-1]
            gap = number - last[0]
            if gap > self.MAX_GAP:
                continue
            # Across a short occlusion continue damped motion (with camera ego-motion when available).
            expected, dx, dy, _ = self._latent_prediction(t, gap, camera_motion=camera_motion)
            x, y, w, h = t["box"]
            projected = [x + dx, y + dy, w, h]
            limit = max(18.0, max(w, h) * (1.25 + 0.12 * gap))
            track_app = t.get("appearance")
            for j, box, loc, det_app in candidates[t["label"]]:
                app_dist = _appearance_distance(track_app, det_app)
                cost = _association_cost(box, loc, projected, expected, limit, app_dist=app_dist, gap=gap)
                if gap > 1:
                    # Allow a target that stopped in scene coordinates while out of sight.
                    base_stopped = t.get("stopped_xy") or last[1:3]
                    stopped_ref = _apply_camera(base_stopped, camera_motion)
                    sdx, sdy = stopped_ref[0] - last[1], stopped_ref[1] - last[2]
                    stopped = _association_cost(
                        box, loc, [x + sdx, y + sdy, w, h], stopped_ref, limit, app_dist=app_dist, gap=gap
                    )
                    cost = min(cost, stopped + 0.65)
                if math.isfinite(cost):
                    edges.append((cost, ti, j))
        assigned = _min_cost_assign(edges)
        obs = []
        for j, d in enumerate(detections):
            eid = d.get("template_id") or assigned.get(j)
            if eid is None:
                eid = f"T{self.next_id:05d}"
                while eid in fixed or eid in self.tracks:
                    self.next_id += 1
                    eid = f"T{self.next_id:05d}"
                self.next_id += 1
            if eid not in self.tracks:
                self.tracks[eid] = dict(
                    label=d["label"], path=[], errors={}, residuals=[]
                )
            obs.append(dict(d, id=eid))
        return obs

    def _prior_preferred_mode(self):
        if not self.priors:
            return None
        rec = self.priors.get("recommended_mode")
        if rec and rec not in ("hold", "ensemble"):
            return rec
        me = self.priors.get("mode_errors")
        if not me or "hold" not in me:
            return None
        candidates = {k: v for k, v in me.items() if k not in ("hold", "ensemble")}
        if not candidates:
            return None
        best = min(candidates, key=candidates.get)
        if candidates[best] + 0.15 < 0.92 * me["hold"]:
            return best
        return None

    def _pair_interactions(self, number, readings, missing_ids):
        """Compute deterministic pairwise spatial proximity, overlap, and front/back occlusion ordering."""
        interactions = []
        by_id = {obs["id"]: obs for obs in readings}
        ordered = sorted(readings, key=lambda o: o["id"])
        for i in range(len(ordered)):
            a = ordered[i]
            box_a = a["box"]
            ca = center(box_a)
            ta = self.tracks[a["id"]]
            for j in range(i + 1, len(ordered)):
                b = ordered[j]
                box_b = b["box"]
                cb = center(box_b)
                tb = self.tracks[b["id"]]
                overlap = iou(box_a, box_b)
                dist = math.dist(ca, cb)
                near_limit = 0.75 * (max(box_a[2:]) + max(box_b[2:]))
                if overlap <= 0.0 and dist > near_limit:
                    continue
                # Closing speed if both were observed on the previous frame.
                closing = None
                if (
                    len(ta["path"]) >= 2
                    and len(tb["path"]) >= 2
                    and ta["path"][-2][0] == number - 1
                    and tb["path"][-2][0] == number - 1
                ):
                    prev_dist = math.dist(ta["path"][-2][1:3], tb["path"][-2][1:3])
                    closing = round(dist - prev_dist, 4)
                if overlap > 0.02:
                    relation = "overlapping"
                elif closing is not None and closing < -0.5:
                    relation = "approaching"
                elif closing is not None and closing > 0.5:
                    relation = "separating"
                else:
                    relation = "near"
                entry = {
                    "pair": [a["id"], b["id"]],
                    "relation": relation,
                    "distance_px": round(dist, 3),
                    "overlap_iou": round(overlap, 4),
                    "closing_px": closing,
                }
                if overlap > 0.02:
                    # Combine auditable pure-CPU front/back occlusion cues (uncalibrated).
                    cues = []
                    da = a["depth"]["ground_contact"]
                    db = b["depth"]["ground_contact"]
                    ground_delta = da - db  # positive -> A has lower bottom edge (closer)
                    cues.append("ground_contact")
                    score_vote = 0.0
                    sa = float(a.get("score", 1.0))
                    sb = float(b.get("score", 1.0))
                    sa_ema = ta.get("score_ema", sa)
                    sb_ema = tb.get("score_ema", sb)
                    if sa_ema > 1e-4 and sb_ema > 1e-4:
                        drop_a = max(0.0, (sa_ema - sa) / sa_ema)
                        drop_b = max(0.0, (sb_ema - sb) / sb_ema)
                        if abs(drop_b - drop_a) > 0.08:
                            score_vote = 0.75 * (drop_b - drop_a)
                            cues.append("appearance_retention")
                    size_delta = (
                        a["depth"]["relative_depth"] - b["depth"]["relative_depth"]
                    )  # negative -> A is closer
                    combined = 1.2 * ground_delta + score_vote - 0.35 * size_delta
                    if abs(combined) >= 0.03:
                        front_id = a["id"] if combined > 0 else b["id"]
                        back_id = b["id"] if combined > 0 else a["id"]
                        entry["front_id"] = front_id
                        entry["back_id"] = back_id
                        entry["depth_confidence"] = round(min(1.0, abs(combined) * 2.0), 4)
                        entry["depth_cues"] = cues
                        entry["calibrated"] = False
                interactions.append(entry)

        # Causal occlusion attribution for unseen tracks that disappeared right next to a visible track.
        for eid in missing_ids:
            t = self.tracks[eid]
            occ_by = t.get("occluded_by")
            if occ_by is None and t["path"]:
                last_box = t["box"]
                last_loc = t["path"][-1][1:3]
                best_occ, best_score = None, 0.0
                for obs in readings:
                    ov = iou(last_box, obs["box"])
                    ox, oy, ow, oh = obs["box"]
                    pad = 0.25 * max(ow, oh)
                    inside_pad = (
                        ox - pad <= last_loc[0] <= ox + ow + pad
                        and oy - pad <= last_loc[1] <= oy + oh + pad
                    )
                    if ov > 0.05 or inside_pad:
                        # Prefer higher overlap and closer visible track.
                        closeness = 1.0 - obs["depth"]["relative_depth"]
                        s = ov + (0.20 if inside_pad else 0.0) + 0.10 * closeness
                        if s > best_score:
                            best_score = s
                            best_occ = obs["id"]
                if best_occ is not None:
                    t["occluded_by"] = best_occ
                    occ_by = best_occ
            if occ_by is not None and occ_by in by_id:
                interactions.append(
                    {
                        "pair": [occ_by, eid],
                        "relation": "occluding",
                        "front_id": occ_by,
                        "back_id": eid,
                        "back_unseen": True,
                        "calibrated": False,
                    }
                )
        return interactions

    def step(self, number, pts, detections, *, camera_motion=None):
        cam_valid = isinstance(camera_motion, dict) and bool(camera_motion.get("valid"))
        cam_moving = _camera_is_moving(camera_motion)
        readings = self.associate(number, detections, camera_motion=camera_motion)
        native = self.project(number, readings)
        radius_scale = self.priors.get("radius_scale", 1.0) if self.priors else 1.0
        prior_mode = self._prior_preferred_mode()
        # Strip internal appearance signatures before committing observations to SQLite records,
        # and only update a track's stored signature when the box is unoccluded by sibling detections.
        incoming_apps = {obs["id"]: obs.pop("appearance", None) for obs in readings}
        crowded = set()
        for i in range(len(readings)):
            for j in range(i + 1, len(readings)):
                if iou(readings[i]["box"], readings[j]["box"]) > 0.15:
                    crowded.add(readings[i]["id"])
                    crowded.add(readings[j]["id"])
        for obs in readings:
            eid = obs["id"]
            t = self.tracks[eid]
            app_sig = incoming_apps.get(eid)
            if app_sig is not None:
                if "appearance" not in t:
                    t["appearance"] = _blend_appearance(None, app_sig)
                elif eid not in crowded:
                    t["appearance"] = _blend_appearance(t["appearance"], app_sig, retain=0.82)
            loc = center(obs["box"])
            prior = t.get("proposals", {})
            contiguous = bool(t["path"] and t["path"][-1][0] == number - 1)
            prev_loc = t["path"][-1][1:3] if contiguous else None
            last_errs = {}
            if contiguous:
                for name, guess in prior.items():
                    error = math.dist(guess, loc)
                    last_errs[name] = error
                    t["errors"][name] = cred_blend(
                        t["errors"].get(name, error), 0.20 * error, 0.80
                    )
                error = math.dist(t["forecast"], loc)
                obs["verified"] = {
                    "error_px": error,
                    "hold_error_px": math.dist(t["path"][-1][1:3], loc),
                    "inside": error <= t["radius"],
                    "previous_mode": t["mode"],
                }
                t["residuals"] = (t["residuals"] + [error])[-32:]
            else:
                obs["verified"] = None
                if t["path"]:
                    t["residuals"] = []
                    t["errors"] = {}
                    t["path"] = []
                    t["ego_v"] = []
                t.pop("occluded_by", None)
            t.pop("latent_xy", None)
            t.pop("stopped_xy", None)

            score_val = float(obs.get("score", 1.0))
            if contiguous and "score_ema" in t:
                score_ema = cred_blend(t["score_ema"], 0.25 * score_val, 0.75)
            else:
                score_ema = score_val

            depth_info, cur_scale, init_scale, looming = _depth_cue(
                obs["box"],
                self.width,
                self.height,
                t.get("scale"),
                t.get("init_scale"),
                t.get("looming", 0.0),
                contiguous,
            )

            path = (t["path"] + [[number, *loc, pts]])[-8:]
            recent = path[-4:]
            velocities = [
                [b[j] - a[j] for j in (1, 2)] for a, b in zip(recent, recent[1:])
            ]
            vel = (
                [median(v[j] for v in velocities) for j in (0, 1)]
                if velocities
                else [0.0, 0.0]
            )
            last_velocity = velocities[-1] if velocities else [0.0, 0.0]
            if len(velocities) >= 2:
                acc = [velocities[-1][j] - velocities[-2][j] for j in (0, 1)]
                v_mag = max(math.hypot(*last_velocity), math.hypot(*velocities[-2]), 1.0)
                a_mag = math.hypot(*acc)
                if a_mag > 1.5 * v_mag:
                    scale_a = 1.5 * v_mag / a_mag
                    acc = [acc[0] * scale_a, acc[1] * scale_a]
                kinematic = [loc[j] + last_velocity[j] + acc[j] for j in (0, 1)]
            else:
                kinematic = [loc[j] + 0.75 * last_velocity[j] for j in (0, 1)]
            damped = [loc[j] + 0.50 * vel[j] for j in (0, 1)]

            ego_hist = list(t.get("ego_v", [])) if contiguous else []
            if contiguous and prev_loc is not None:
                warped_prev = _apply_camera(prev_loc, camera_motion) if cam_valid else list(prev_loc)
                ego_v_now = [loc[0] - warped_prev[0], loc[1] - warped_prev[1]]
                ego_hist = (ego_hist + [ego_v_now])[-4:]
            ego_vel = (
                [median(v[j] for v in ego_hist) for j in (0, 1)]
                if ego_hist
                else [0.0, 0.0]
            )

            prop = {
                "hold": loc,
                "velocity": [loc[j] + vel[j] for j in (0, 1)],
                "world": native[eid],
                "recent": [loc[j] + 0.75 * last_velocity[j] for j in (0, 1)],
                "kinematic": kinematic,
                "damped": damped,
            }
            if cam_moving:
                ego_hold = _apply_camera(loc, camera_motion)
                if len(ego_hist) >= 2:
                    ego_acc = [ego_hist[-1][j] - ego_hist[-2][j] for j in (0, 1)]
                    ev_mag = max(math.hypot(*ego_hist[-1]), math.hypot(*ego_hist[-2]), 1.0)
                    ea_mag = math.hypot(*ego_acc)
                    if ea_mag > 1.5 * ev_mag:
                        scale_ea = 1.5 * ev_mag / ea_mag
                        ego_acc = [ego_acc[0] * scale_ea, ego_acc[1] * scale_ea]
                    ego_next_local = [loc[j] + ego_hist[-1][j] + ego_acc[j] for j in (0, 1)]
                else:
                    ego_next_local = [loc[j] + ego_vel[j] for j in (0, 1)]
                prop["ego_hold"] = ego_hold
                prop["ego_kinematic"] = _apply_camera(ego_next_local, camera_motion)
            prop = {
                k: _clamp_point(point, self.width, self.height)
                for k, point in prop.items()
            }
            mode = "hold"
            forecast = prop["hold"]
            n_res = len(t["residuals"])
            if n_res >= 3:
                best = min(prop, key=lambda k: t["errors"].get(k, float("inf")))
                best_err = t["errors"].get(best, 0.0)
                hold_err = t["errors"].get("hold", 0.0)
                if best != "hold" and best_err + 0.15 < 0.95 * hold_err:
                    if last_errs.get(best, float("inf")) <= 0.35:
                        mode = best
                        forecast = prop[best]
                    else:
                        cutoff = min(hold_err, 1.35 * best_err + 0.35)
                        tau = max(0.25, 0.45 * best_err)
                        weights = {
                            k: cred_factor(1.0 / tau, max(0.0, t["errors"].get(k, float("inf")) - best_err))
                            for k in prop
                            if k != "hold" and t["errors"].get(k, float("inf")) <= cutoff
                        }
                        wsum = sum(weights.values())
                        if wsum > 0:
                            forecast = _clamp_point(
                                [
                                    sum(w * prop[k][j] for k, w in weights.items()) / wsum
                                    for j in (0, 1)
                                ],
                                self.width,
                                self.height,
                            )
                            mode = "ensemble" if len(weights) >= 2 else best
                        else:
                            mode = best
                            forecast = prop[best]
            elif n_res >= 1 and prior_mode in prop and len(velocities) >= 1:
                # Memory-calibrated fast adaptation: prior proposes, live observation verifies!
                # Requires both live motion evidence and that the prior-preferred mode beats hold.
                pm_err = t["errors"].get(prior_mode, float("inf"))
                hold_err = t["errors"].get("hold", 0.0)
                if pm_err + 0.15 < 0.92 * hold_err:
                    mode = prior_mode
                    forecast = prop[prior_mode]
            elif cam_moving and n_res >= 1:
                # During cold start, only pure camera warp (ego_hold) may fire early;
                # ego_kinematic waits for the standard n_res >= 3 verification gate.
                eh_err = t["errors"].get("ego_hold", float("inf"))
                hold_err = t["errors"].get("hold", 0.0)
                if eh_err + 0.25 < 0.85 * hold_err:
                    mode = "ego_hold"
                    forecast = prop["ego_hold"]

            radius = _error_radius(t["residuals"], obs["box"], radius_scale=radius_scale)
            ego_step = ego_vel if cam_valid else [forecast[0] - loc[0], forecast[1] - loc[1]]
            t.update(
                path=path,
                box=obs["box"],
                forecast=forecast,
                proposals=prop,
                mode=mode,
                radius=round(radius, 4),
                scale=cur_scale,
                init_scale=init_scale,
                looming=looming,
                score_ema=score_ema,
                ego_v=ego_hist,
                ego_step=[round(ego_step[0], 5), round(ego_step[1], 5)],
            )
            obs.update(
                next_xy=t["forecast"],
                radius_px=t["radius"],
                mode=mode,
                evidence=n_res,
                native_next_xy=prop["world"],
                depth=depth_info,
            )
            if cam_valid:
                obs["ego_velocity_px"] = [round(ego_vel[0], 4), round(ego_vel[1], 4)]

        observed = {r["id"] for r in readings}
        missing = []
        latent = {}
        for eid in list(self.tracks):
            if eid in observed:
                continue
            gap = number - self.tracks[eid]["path"][-1][0]
            if gap > self.MAX_GAP:
                del self.tracks[eid]
            else:
                missing.append(eid)
        interactions = self._pair_interactions(number, readings, missing)
        for t in self.tracks.values():
            t.pop("front_occluders", None)
            t.pop("overlap_siblings", None)
        for inter in interactions:
            pair = inter.get("pair")
            if inter.get("relation") == "overlapping" and inter.get("overlap_iou", 0.0) >= 0.15 and pair:
                for a_id, b_id in ((pair[0], pair[1]), (pair[1], pair[0])):
                    if a_id in self.tracks:
                        sibs = self.tracks[a_id].setdefault("overlap_siblings", [])
                        if b_id not in sibs:
                            sibs.append(b_id)
            front_id, back_id = inter.get("front_id"), inter.get("back_id")
            if front_id and back_id and back_id in self.tracks:
                fronts = self.tracks[back_id].setdefault("front_occluders", [])
                if front_id not in fronts:
                    fronts.append(front_id)
        for t in self.tracks.values():
            if "front_occluders" in t:
                t["front_occluders"].sort()
            if "overlap_siblings" in t:
                t["overlap_siblings"].sort()
        for eid in missing:
            t = self.tracks[eid]
            gap = number - t["path"][-1][0]
            expected, _, _, latent_radius = self._latent_prediction(t, gap, camera_motion=camera_motion)
            t["latent_xy"] = expected
            prev_stopped = t.get("stopped_xy") if gap > 1 else t["path"][-1][1:3]
            if prev_stopped is None:
                prev_stopped = t["path"][-1][1:3]
            t["stopped_xy"] = _clamp_point(_apply_camera(prev_stopped, camera_motion), self.width, self.height) if cam_valid else list(prev_stopped)
            latent[eid] = {
                "gap_frames": gap,
                "expected_xy": expected,
                "radius_px": latent_radius,
                "observed": False,
                "occluded_by": t.get("occluded_by"),
                "ego_compensated": bool(cam_moving),
            }
        rec = {
            "n": number,
            "time": pts,
            "objects": readings,
            "unseen": missing,
            "latent": latent,
            "interactions": interactions,
        }
        if camera_motion is not None:
            rec["camera"] = camera_motion
        return rec
