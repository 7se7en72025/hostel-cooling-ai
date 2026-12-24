// Beam-search cooling planner. planner.py is the reference implementation.
//
// Arithmetic keeps the reference's order of operations so that both give the
// same schedule and cost. The speed comes from work that does not depend on
// the indoor state: heat balance terms, decay factors, fan relief and penalties
// are computed once per hour and action, then reused by every beam entry.

#include <algorithm>
#include <atomic>
#include <cmath>
#include <cstdint>
#include <limits>
#include <new>
#include <system_error>
#include <thread>
#include <vector>

#ifdef _WIN32
#define API extern "C" __declspec(dllexport)
#else
#define API extern "C" __attribute__((visibility("default")))
#endif

// Layouts are mirrored by the NumPy dtypes in native.py.
struct Room {
    double area_m2, height_m, ua_w_k, capacity_j_k, window_m2, glazing_g;
    double fan_w[4], fan_speed_ms[4];
    int64_t orientation;  // north, south, east, west
};
struct Hour {
    double outdoor_c, outdoor_rh, solar_w_m2, wind_ms, hour;
    int64_t activity;  // study, sleep, away
    int64_t window_blocked;
};
struct Preference {
    double target_c[3];  // indexed by activity
    double tolerance_c, noise_weight, energy_weight;
    int64_t sleep_max_fan, study_airflow;
};
struct Start {
    double indoor_c, rh;
    int64_t fan;
    double window;
    int64_t curtain;
};
struct Result {
    double cost, lower_bound, first_hour_c, first_hour_rh;
    int64_t evaluations, status;
};
struct Action {
    int32_t fan, half_windows, curtain;
};

enum Status : int64_t { OK = 0, BAD_INPUT = 1, STATE_OUT_OF_RANGE = 2, NO_MEMORY = 3 };

namespace {

constexpr int STEPS = 4, MAX_HOURS = 24, MAX_BEAM = 256, MAX_ACTIONS = 24;
constexpr double SECONDS = 15 * 60;

// False for NaN, so corrupt telemetry is rejected before any planning.
bool within(double v, double lo, double hi) { return v >= lo && v <= hi; }

double saturation_pa(double t) { return 610.94 * std::exp(17.625 * t / (t + 243.04)); }

double humidity_ratio(double rh, double saturation) {
    const double vapour = rh / 100 * saturation;
    return 0.62198 * vapour / (101325 - vapour);
}

bool valid(const Room& r) {
    for (int i = 0; i < 4; ++i)
        if (!within(r.fan_w[i], 0, 300) || !within(r.fan_speed_ms[i], 0, 2)) return false;
    return within(r.area_m2, 4, 100) && within(r.height_m, 2, 5) && within(r.ua_w_k, 1, 500) &&
           within(r.capacity_j_k, 100000, 50000000) && within(r.window_m2, 0.1, 15) &&
           within(r.glazing_g, 0.05, 1) && r.orientation >= 0 && r.orientation <= 3;
}
bool valid(const Hour& h) {
    return within(h.outdoor_c, -10, 55) && within(h.outdoor_rh, 1, 100) &&
           within(h.solar_w_m2, 0, 1400) && within(h.wind_ms, 0, 15) && within(h.hour, 0, 24) &&
           h.activity >= 0 && h.activity <= 2 && (h.window_blocked == 0 || h.window_blocked == 1);
}
bool valid(const Preference& p) {
    for (double t : p.target_c)
        if (!within(t, 20, 34)) return false;
    return within(p.tolerance_c, 0.5, 4) && within(p.noise_weight, 0, 3) &&
           within(p.energy_weight, 0, 3) && p.sleep_max_fan >= 0 && p.sleep_max_fan <= 3 &&
           (p.study_airflow == 0 || p.study_airflow == 1);
}
bool valid(const Start& s) {
    return within(s.indoor_c, 5, 50) && within(s.rh, 1, 100) && s.fan >= 0 && s.fan <= 3 &&
           (s.window == 0 || s.window == 0.5 || s.window == 1) &&
           (s.curtain == 0 || s.curtain == 1);
}

// Everything about one action in one hour that is independent of indoor state.
struct Prepared {
    Action action;
    double equilibrium_c[STEPS], heat_decay, moisture_eq, moisture_decay;
    double relief, noise, stuffy, energy;
};

struct Node {
    double cost, indoor_c, rh, saturation;
};
struct Candidate {
    double cost, indoor_c, rh, saturation;
    int32_t parent, action;
};
struct Link {
    int32_t parent;
    Action action;
};

int prepare(const Room& room, const Hour& h, const Preference& p, Prepared* out) {
    const bool away = h.activity == 2, sleep = h.activity == 1, study = h.activity == 0;
    const int fans = away ? 1 : 1 + (sleep ? static_cast<int>(p.sleep_max_fan) : 3);
    const int windows = h.window_blocked ? 1 : 3;
    const double volume = room.area_m2 * room.height_m;
    const double outdoor_w = humidity_ratio(h.outdoor_rh, saturation_pa(h.outdoor_c));
    const double internal = away ? 8 : sleep ? 75 : 120;
    const double moisture_kg_s = away ? 0 : 0.04 / 3600;

    double orientation[STEPS];
    double clock = h.hour;
    for (double& factor : orientation) {
        const bool morning = clock < 12;
        factor = room.orientation == 0   ? 0.4
                 : room.orientation == 1 ? 0.75
                 : room.orientation == 2 ? (morning ? 1 : 0.35)
                                         : (morning ? 0.35 : 1);
        clock = std::fmod(clock + 0.25, 24);
    }

    int n = 0;
    for (int fan = 0; fan < fans; ++fan)
        for (int half = 0; half < windows; ++half)
            for (int curtain = 0; curtain < 2; ++curtain) {
                Prepared& a = out[n++];
                const double window = half * 0.5, fan_w = room.fan_w[fan];
                a.action = {fan, half, curtain};
                const double ach = 0.4 + window * (1 + 2 * h.wind_ms);
                const double flow = ach * volume / 3600;
                const double conductance = room.ua_w_k + 1.2 * 1006 * flow;
                for (int s = 0; s < STEPS; ++s) {
                    const double solar = room.window_m2 * room.glazing_g * h.solar_w_m2 *
                                         orientation[s] * (curtain ? 0.25 : 1);
                    a.equilibrium_c[s] = h.outdoor_c + (solar + internal + fan_w) / conductance;
                }
                a.heat_decay = std::exp(-conductance * SECONDS / room.capacity_j_k);
                a.moisture_eq = outdoor_w + moisture_kg_s / (1.2 * flow);
                a.moisture_decay = std::exp(-flow * SECONDS / volume);
                const double speed =
                    std::min(1.8, room.fan_speed_ms[fan] + 0.12 * window * h.wind_ms);
                a.relief = 1.6 * std::pow(std::max(0.0, speed - 0.1), 0.6);
                const double level = fan / 3.0;
                a.noise = p.noise_weight * (level * level) * (sleep ? 1 : 0.15);
                a.stuffy = 0.25 * (p.study_airflow && study && fan == 0 ? 1 : 0);
                a.energy = p.energy_weight * (fan_w * 15 / 60) / 16.25;
            }
    return n;
}

double thermal_vote(double error) {
    const double clipped = std::max(-4.0, std::min(4.0, error));
    double weighted = 0, total = 0;
    for (int i = 0; i < 5; ++i) {
        const double membership = std::max(0.0, 1 - std::fabs(clipped - (2 * i - 4)) / 2);
        weighted += membership * (1.5 * i - 3);
        total += membership;
    }
    return weighted / total;
}

struct Workspace {
    std::vector<Node> beam;
    std::vector<Candidate> candidates;
    std::vector<Link> links;
    Prepared prepared[MAX_ACTIONS];
};

Status search(const Room& room, const Hour* hours, int horizon, const Preference& p,
              const Start& start, int width, Workspace& ws, Action* schedule, Result& out) {
    if (!valid(room) || !valid(p) || !valid(start)) return BAD_INPUT;
    for (int h = 0; h < horizon; ++h)
        if (!valid(hours[h])) return BAD_INPUT;

    ws.links.resize(static_cast<size_t>(horizon) * width);
    ws.beam.assign(1, {0, start.indoor_c, start.rh, saturation_pa(start.indoor_c)});
    double bound = std::numeric_limits<double>::infinity();
    out.evaluations = 0;

    for (int h = 0; h < horizon; ++h) {
        const Hour& row = hours[h];
        const bool occupied = row.activity != 2;
        const double target = p.target_c[row.activity];
        const int actions = prepare(room, row, p, ws.prepared);
        ws.candidates.clear();

        for (int b = 0; b < static_cast<int>(ws.beam.size()); ++b) {
            const Node& node = ws.beam[b];
            double fan = static_cast<double>(start.fan), window = start.window;
            double curtain = static_cast<double>(start.curtain);
            if (h) {
                const Action& last = ws.links[static_cast<size_t>(h - 1) * width + b].action;
                fan = last.fan, window = last.half_windows * 0.5, curtain = last.curtain;
            }
            for (int i = 0; i < actions; ++i) {
                const Prepared& a = ws.prepared[i];
                double t = node.indoor_c, rh = node.rh, saturation = node.saturation, cost = 0;
                for (int s = 0; s < STEPS; ++s) {
                    const double w0 = humidity_ratio(rh, saturation);
                    t = a.equilibrium_c[s] + (t - a.equilibrium_c[s]) * a.heat_decay;
                    if (!within(t, 5, 50)) return STATE_OUT_OF_RANGE;
                    const double w = a.moisture_eq + (w0 - a.moisture_eq) * a.moisture_decay;
                    const double vapour = 101325 * w / (0.62198 + w);
                    saturation = saturation_pa(t);
                    rh = std::max(1.0, std::min(100.0, 100 * vapour / saturation));
                    if (occupied) {
                        const double error = t - (t > 25 ? a.relief : 0) +
                                             std::max(0.0, rh - 60) * 0.018 - target;
                        cost += std::fabs(thermal_vote(error)) +
                                0.5 * (std::fabs(error) > p.tolerance_c ? 1 : 0);
                        cost += a.noise;
                        cost += a.stuffy;
                    }
                    cost += a.energy;
                }
                cost /= STEPS;
                cost += 0.035 * (std::fabs(a.action.fan - fan) +
                                 std::fabs(a.action.half_windows * 0.5 - window) +
                                 std::fabs(a.action.curtain - curtain));
                ws.candidates.push_back({node.cost + cost, t, rh, saturation, b, i});
            }
        }

        out.evaluations += static_cast<int64_t>(ws.candidates.size());
        // Ties keep generation order, as Python's stable sort does.
        const auto cheaper = [](const Candidate& x, const Candidate& y) {
            if (x.cost != y.cost) return x.cost < y.cost;
            return x.parent != y.parent ? x.parent < y.parent : x.action < y.action;
        };
        const int found = static_cast<int>(ws.candidates.size()), keep = std::min(found, width);
        std::partial_sort(ws.candidates.begin(),
                          ws.candidates.begin() + std::min(found, width + 1),
                          ws.candidates.end(), cheaper);
        if (found > width) bound = std::min(bound, ws.candidates[width].cost);
        ws.beam.clear();
        for (int k = 0; k < keep; ++k) {
            const Candidate& c = ws.candidates[k];
            ws.beam.push_back({c.cost, c.indoor_c, c.rh, c.saturation});
            ws.links[static_cast<size_t>(h) * width + k] = {c.parent, ws.prepared[c.action].action};
        }
    }

    for (int h = horizon - 1, k = 0; h >= 0; --h) {
        const Link& link = ws.links[static_cast<size_t>(h) * width + k];
        schedule[h] = link.action;
        k = link.parent;
    }
    out.cost = ws.beam[0].cost;
    out.lower_bound = std::min(out.cost, bound);

    // State after the first hour, for closed-loop simulation. Recomputed because
    // the search keeps only the states of the current layer.
    prepare(room, hours[0], p, ws.prepared);
    const Prepared* first = ws.prepared;
    while (first->action.fan != schedule[0].fan ||
           first->action.half_windows != schedule[0].half_windows ||
           first->action.curtain != schedule[0].curtain)
        ++first;
    double t = start.indoor_c, rh = start.rh;
    for (double equilibrium : first->equilibrium_c) {
        const double w0 = humidity_ratio(rh, saturation_pa(t));
        t = equilibrium + (t - equilibrium) * first->heat_decay;
        const double w = first->moisture_eq + (w0 - first->moisture_eq) * first->moisture_decay;
        rh = std::max(1.0, std::min(100.0, 100 * (101325 * w / (0.62198 + w)) / saturation_pa(t)));
    }
    out.first_hour_c = t;
    out.first_hour_rh = rh;
    return OK;
}

}  // namespace

API int64_t hostel_planner_abi() { return 1; }

// Plans `count` independent rooms. hours and schedules hold `horizon` entries
// per room. One bad room gets its own status and does not affect the others.
// Returns nonzero only when the call itself is malformed.
API int64_t hostel_plan_batch(const Room* rooms, const Hour* hours, const Preference* preferences,
                              const Start* starts, int64_t count, int64_t horizon, int64_t width,
                              int64_t threads, Action* schedules, Result* results) {
    if (!rooms || !hours || !preferences || !starts || !schedules || !results || count < 0 ||
        horizon < 1 || horizon > MAX_HOURS || width < 1 || width > MAX_BEAM || threads < 1 ||
        threads > 256)
        return BAD_INPUT;

    std::atomic<int64_t> next{0};
    const auto work = [&]() noexcept {
        constexpr int64_t chunk = 16;
        Workspace ws;
        for (int64_t from; (from = next.fetch_add(chunk)) < count;)
            for (int64_t i = from; i < std::min(count, from + chunk); ++i) {
                Action* schedule = schedules + i * horizon;
                std::fill(schedule, schedule + horizon, Action{0, 0, 0});
                const double nan = std::numeric_limits<double>::quiet_NaN();
                Result r{nan, nan, nan, nan, 0, OK};
                try {
                    r.status = search(rooms[i], hours + i * horizon, static_cast<int>(horizon),
                                      preferences[i], starts[i], static_cast<int>(width), ws,
                                      schedule, r);
                } catch (const std::bad_alloc&) {
                    r.status = NO_MEMORY;
                }
                results[i] = r;
            }
    };

    std::vector<std::thread> pool;
    try {
        for (int64_t t = 1; t < std::min(threads, count); ++t) pool.emplace_back(work);
    } catch (const std::system_error&) {
        // Fewer threads than asked for: the remaining ones still finish the queue.
    } catch (const std::bad_alloc&) {
    }
    work();
    for (std::thread& t : pool) t.join();
    return OK;
}
