// Beam-search cooling planners. planner.py (one person) and roommates.py (shared
// rooms) are the reference implementations.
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
constexpr int MAX_PEOPLE = 4;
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
    double relief, fan_wh;
    double noise, stuffy, energy;  // for the one-person planner
};

double noise_cost(const Preference& p, int fan, bool sleep) {
    const double level = fan / 3.0;
    return p.noise_weight * (level * level) * (sleep ? 1 : 0.15);
}
double stuffy_cost(const Preference& p, int fan, bool study) {
    return 0.25 * (p.study_airflow && study && fan == 0 ? 1 : 0);
}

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

// Fills the allowed actions for one hour in the reference's order. max_fan is
// already capped for sleepers, or 0 when nobody is in the room.
int prepare(const Room& room, const Hour& h, int max_fan, double internal, double moisture_kg_s,
            Prepared* out) {
    const int windows = h.window_blocked ? 1 : 3;
    const double volume = room.area_m2 * room.height_m;
    const double outdoor_w = humidity_ratio(h.outdoor_rh, saturation_pa(h.outdoor_c));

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
    for (int fan = 0; fan <= max_fan; ++fan)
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
                a.fan_wh = fan_w * 15 / 60;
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

// Moves indoor air 15 minutes ahead. False if it leaves the model's valid range.
bool advance(const Prepared& a, int step, double& t, double& rh, double& saturation) {
    const double w0 = humidity_ratio(rh, saturation);
    t = a.equilibrium_c[step] + (t - a.equilibrium_c[step]) * a.heat_decay;
    if (!within(t, 5, 50)) return false;
    const double w = a.moisture_eq + (w0 - a.moisture_eq) * a.moisture_decay;
    const double vapour = 101325 * w / (0.62198 + w);
    saturation = saturation_pa(t);
    rh = std::max(1.0, std::min(100.0, 100 * vapour / saturation));
    return true;
}

// Felt temperature minus the target.
double thermal_error(const Prepared& a, double t, double rh, double target) {
    return t - (t > 25 ? a.relief : 0) + std::max(0.0, rh - 60) * 0.018 - target;
}
double violation_cost(double error, double tolerance) {
    return 0.5 * (std::fabs(error) > tolerance ? 1 : 0);
}

double switching_cost(const Action& to, double fan, double window, double curtain) {
    return 0.035 * (std::fabs(to.fan - fan) + std::fabs(to.half_windows * 0.5 - window) +
                    std::fabs(to.curtain - curtain));
}

// Keeps the cheapest `width` candidates in order, and the best cut one in `bound`.
// Ties keep generation order, as Python's stable sort does.
template <class C>
int prune(std::vector<C>& candidates, int width, double& bound) {
    const auto cheaper = [](const C& x, const C& y) {
        if (x.cost != y.cost) return x.cost < y.cost;
        return x.parent != y.parent ? x.parent < y.parent : x.action < y.action;
    };
    const int found = static_cast<int>(candidates.size());
    std::partial_sort(candidates.begin(), candidates.begin() + std::min(found, width + 1),
                      candidates.end(), cheaper);
    if (found > width) bound = std::min(bound, candidates[width].cost);
    return std::min(found, width);
}

// Shared-room search. Each entry carries every person's running discomfort,
// because the worst-off person is only known once hours are added up.
struct Person {
    double target_c, tolerance_c, noise[4], stuffy[4];
    int index;
};
struct SharedNode {
    double shared, discomfort[MAX_PEOPLE], indoor_c, rh, saturation;
};
struct SharedCandidate {
    double cost;
    int32_t parent, action;
    SharedNode node;
};

struct Workspace {
    std::vector<Node> beam, first;
    std::vector<Candidate> candidates;
    std::vector<SharedNode> shared_beam, shared_first;
    std::vector<SharedCandidate> shared_candidates;
    std::vector<Link> links;
    Prepared prepared[MAX_ACTIONS];
};

struct Previous {
    double fan, window, curtain;
};
Previous previous(const Workspace& ws, const Start& start, int hour, int width, int entry) {
    if (!hour)
        return {static_cast<double>(start.fan), start.window, static_cast<double>(start.curtain)};
    const Action& a = ws.links[static_cast<size_t>(hour - 1) * width + entry].action;
    return {static_cast<double>(a.fan), a.half_windows * 0.5, static_cast<double>(a.curtain)};
}

// Follows the best entry back to its first hour. Returns its index in that hour.
int trace(const Workspace& ws, int horizon, int width, Action* schedule) {
    int entry = 0, k = 0;
    for (int h = horizon - 1; h >= 0; --h) {
        const Link& link = ws.links[static_cast<size_t>(h) * width + k];
        schedule[h] = link.action;
        entry = k;
        k = link.parent;
    }
    return entry;
}

Status search(const Room& room, const Hour* hours, int horizon, const Preference& p,
              const Start& start, int width, Workspace& ws, Action* schedule, Result& out) {
    if (!valid(room) || !valid(p) || !valid(start)) return BAD_INPUT;
    for (int h = 0; h < horizon; ++h)
        if (!valid(hours[h])) return BAD_INPUT;

    ws.links.resize(static_cast<size_t>(horizon) * width);
    ws.beam.assign(1, {0, start.indoor_c, start.rh, saturation_pa(start.indoor_c)});
    double bound = std::numeric_limits<double>::infinity();

    for (int h = 0; h < horizon; ++h) {
        const Hour& row = hours[h];
        const bool study = row.activity == 0, sleep = row.activity == 1, away = row.activity == 2;
        const double target = p.target_c[row.activity];
        const int max_fan = away ? 0 : sleep ? static_cast<int>(p.sleep_max_fan) : 3;
        const int actions = prepare(room, row, max_fan, away ? 8 : sleep ? 75 : 120,
                                    away ? 0 : 0.04 / 3600, ws.prepared);
        for (int i = 0; i < actions; ++i) {
            Prepared& a = ws.prepared[i];
            a.noise = noise_cost(p, a.action.fan, sleep);
            a.stuffy = stuffy_cost(p, a.action.fan, study);
            a.energy = p.energy_weight * a.fan_wh / 16.25;
        }

        ws.candidates.clear();
        for (int b = 0; b < static_cast<int>(ws.beam.size()); ++b) {
            const Node& node = ws.beam[b];
            const Previous last = previous(ws, start, h, width, b);
            for (int i = 0; i < actions; ++i) {
                const Prepared& a = ws.prepared[i];
                double t = node.indoor_c, rh = node.rh, saturation = node.saturation, cost = 0;
                for (int s = 0; s < STEPS; ++s) {
                    if (!advance(a, s, t, rh, saturation)) return STATE_OUT_OF_RANGE;
                    if (!away) {
                        const double error = thermal_error(a, t, rh, target);
                        cost += std::fabs(thermal_vote(error)) +
                                violation_cost(error, p.tolerance_c);
                        cost += a.noise;
                        cost += a.stuffy;
                    }
                    cost += a.energy;
                }
                cost /= STEPS;
                cost += switching_cost(a.action, last.fan, last.window, last.curtain);
                ws.candidates.push_back({node.cost + cost, t, rh, saturation, b, i});
            }
        }

        out.evaluations += static_cast<int64_t>(ws.candidates.size());
        const int keep = prune(ws.candidates, width, bound);
        ws.beam.clear();
        for (int k = 0; k < keep; ++k) {
            const Candidate& c = ws.candidates[k];
            ws.beam.push_back({c.cost, c.indoor_c, c.rh, c.saturation});
            ws.links[static_cast<size_t>(h) * width + k] = {c.parent, ws.prepared[c.action].action};
        }
        if (!h) ws.first = ws.beam;
    }

    const Node& first = ws.first[trace(ws, horizon, width, schedule)];
    out.first_hour_c = first.indoor_c;
    out.first_hour_rh = first.rh;
    out.cost = ws.beam[0].cost;
    out.lower_bound = std::min(out.cost, bound);
    return OK;
}

Status search_shared(const Room& room, const Hour* hours, int horizon, const Preference* p,
                     const int64_t* activities, int people, const Start& start, double fairness,
                     int width, Workspace& ws, Action* schedule, double* discomfort, Result& out) {
    if (!valid(room) || !valid(start)) return BAD_INPUT;
    double energy_weight = 0;
    for (int i = 0; i < people; ++i) {
        if (!valid(p[i])) return BAD_INPUT;
        energy_weight += p[i].energy_weight;
    }
    energy_weight /= people;
    for (int h = 0; h < horizon; ++h) {
        if (!valid(hours[h])) return BAD_INPUT;
        for (int i = 0; i < people; ++i)
            if (activities[h * people + i] < 0 || activities[h * people + i] > 2) return BAD_INPUT;
    }

    ws.links.resize(static_cast<size_t>(horizon) * width);
    ws.shared_beam.assign(
        1, {0, {0, 0, 0, 0}, start.indoor_c, start.rh, saturation_pa(start.indoor_c)});
    double bound = std::numeric_limits<double>::infinity();

    for (int h = 0; h < horizon; ++h) {
        Person present[MAX_PEOPLE];
        int count = 0, max_fan = 3;
        double internal = 0;
        for (int i = 0; i < people; ++i) {
            const int64_t activity = activities[h * people + i];
            if (activity == 2) continue;
            const bool sleep = activity == 1;
            Person& person = present[count++];
            person.index = i;
            person.target_c = p[i].target_c[activity];
            person.tolerance_c = p[i].tolerance_c;
            for (int fan = 0; fan < 4; ++fan) {
                person.noise[fan] = noise_cost(p[i], fan, sleep);
                person.stuffy[fan] = stuffy_cost(p[i], fan, !sleep);
            }
            if (sleep) max_fan = std::min(max_fan, static_cast<int>(p[i].sleep_max_fan));
            internal += sleep ? 75 : 120;
        }
        const int actions = prepare(room, hours[h], count ? max_fan : 0, count ? internal : 8,
                                    0.04 / 3600 * count, ws.prepared);

        ws.shared_candidates.clear();
        for (int b = 0; b < static_cast<int>(ws.shared_beam.size()); ++b) {
            const SharedNode& node = ws.shared_beam[b];
            const Previous last = previous(ws, start, h, width, b);
            for (int i = 0; i < actions; ++i) {
                const Prepared& a = ws.prepared[i];
                const int fan = a.action.fan;
                SharedNode end = node;
                double felt[MAX_PEOPLE] = {0, 0, 0, 0}, shared = 0;
                for (int s = 0; s < STEPS; ++s) {
                    if (!advance(a, s, end.indoor_c, end.rh, end.saturation))
                        return STATE_OUT_OF_RANGE;
                    for (int k = 0; k < count; ++k) {
                        const Person& person = present[k];
                        const double error =
                            thermal_error(a, end.indoor_c, end.rh, person.target_c);
                        // Unlike the vote, this keeps rising in extreme heat. See roommates.py.
                        felt[person.index] += 0.75 * std::fabs(error) +
                                              violation_cost(error, person.tolerance_c) +
                                              person.noise[fan] + person.stuffy[fan];
                    }
                    shared += energy_weight * a.fan_wh / 16.25;
                }
                end.shared += shared / STEPS +
                              switching_cost(a.action, last.fan, last.window, last.curtain);
                double sum = 0, worst = 0;
                for (int k = 0; k < people; ++k) {
                    end.discomfort[k] += felt[k] / STEPS;
                    sum += end.discomfort[k];
                    worst = std::max(worst, end.discomfort[k]);
                }
                const double cost =
                    end.shared + (1 - fairness) * (sum / people) + fairness * worst;
                ws.shared_candidates.push_back({cost, b, i, end});
            }
        }

        out.evaluations += static_cast<int64_t>(ws.shared_candidates.size());
        const int keep = prune(ws.shared_candidates, width, bound);
        out.cost = ws.shared_candidates[0].cost;
        ws.shared_beam.clear();
        for (int k = 0; k < keep; ++k) {
            const SharedCandidate& c = ws.shared_candidates[k];
            ws.shared_beam.push_back(c.node);
            ws.links[static_cast<size_t>(h) * width + k] = {c.parent, ws.prepared[c.action].action};
        }
        if (!h) ws.shared_first = ws.shared_beam;
    }

    const SharedNode& first = ws.shared_first[trace(ws, horizon, width, schedule)];
    out.first_hour_c = first.indoor_c;
    out.first_hour_rh = first.rh;
    out.lower_bound = std::min(out.cost, bound);
    std::copy_n(ws.shared_beam[0].discomfort, people, discomfort);
    return OK;
}

// Runs plan(room index, workspace, result) for every room. A room that fails
// keeps a status and blank output, and the others carry on.
template <class Plan>
void for_each_room(int64_t count, int64_t threads, Result* results, const Plan& plan) {
    std::atomic<int64_t> next{0};
    const auto work = [&]() noexcept {
        constexpr int64_t chunk = 16;
        Workspace ws;
        for (int64_t from; (from = next.fetch_add(chunk)) < count;)
            for (int64_t i = from; i < std::min(count, from + chunk); ++i) {
                const double nan = std::numeric_limits<double>::quiet_NaN();
                const Result blank{nan, nan, nan, nan, 0, OK};
                Result r = blank;
                Status status;
                try {
                    status = plan(i, ws, r);
                } catch (const std::bad_alloc&) {
                    status = NO_MEMORY;
                }
                if (status != OK) r = blank;
                r.status = status;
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
}

bool valid_call(int64_t count, int64_t horizon, int64_t width, int64_t threads) {
    return count >= 0 && horizon >= 1 && horizon <= MAX_HOURS && width >= 1 && width <= MAX_BEAM &&
           threads >= 1 && threads <= 256;
}

}  // namespace

API int64_t hostel_planner_abi() { return 2; }

// Plans `count` independent rooms. hours and schedules hold `horizon` entries
// per room. Returns nonzero only when the call itself is malformed.
API int64_t hostel_plan_batch(const Room* rooms, const Hour* hours, const Preference* preferences,
                              const Start* starts, int64_t count, int64_t horizon, int64_t width,
                              int64_t threads, Action* schedules, Result* results) {
    if (!rooms || !hours || !preferences || !starts || !schedules || !results ||
        !valid_call(count, horizon, width, threads))
        return BAD_INPUT;
    std::fill_n(schedules, count * horizon, Action{0, 0, 0});
    for_each_room(count, threads, results, [&](int64_t i, Workspace& ws, Result& r) {
        return search(rooms[i], hours + i * horizon, static_cast<int>(horizon), preferences[i],
                      starts[i], static_cast<int>(width), ws, schedules + i * horizon, r);
    });
    return OK;
}

// As above for rooms with `people` roommates each. preferences and discomfort
// hold `people` entries per room, activities holds horizon * people. The
// activity inside each Hour is ignored.
API int64_t hostel_plan_shared_batch(const Room* rooms, const Hour* hours,
                                     const Preference* preferences, const int64_t* activities,
                                     const Start* starts, int64_t count, int64_t horizon,
                                     int64_t people, double fairness, int64_t width,
                                     int64_t threads, Action* schedules, double* discomfort,
                                     Result* results) {
    if (!rooms || !hours || !preferences || !activities || !starts || !schedules || !discomfort ||
        !results || !valid_call(count, horizon, width, threads) || people < 1 ||
        people > MAX_PEOPLE || !within(fairness, 0, 1))
        return BAD_INPUT;
    std::fill_n(schedules, count * horizon, Action{0, 0, 0});
    std::fill_n(discomfort, count * people, std::numeric_limits<double>::quiet_NaN());
    for_each_room(count, threads, results, [&](int64_t i, Workspace& ws, Result& r) {
        return search_shared(rooms[i], hours + i * horizon, static_cast<int>(horizon),
                             preferences + i * people, activities + i * horizon * people,
                             static_cast<int>(people), starts[i], fairness,
                             static_cast<int>(width), ws, schedules + i * horizon,
                             discomfort + i * people, r);
    });
    return OK;
}
