// Feeds random and damaged input to the planner. Meant to run under a sanitizer:
//
//   cmake -S native -B build/asan -DSANITIZE=address,undefined
//   cmake --build build/asan --target planner_check
//   build/asan/planner_check 3000
//
// Use -DSANITIZE=thread to look for data races.

#include "planner.cpp"

#include <cstdio>
#include <cstdlib>
#include <cstring>
#include <random>

namespace {

std::mt19937_64 rng;
double damage;  // share of damaged values in the current batch

double unit() { return std::uniform_real_distribution<double>(0, 1)(rng); }

double value(double lo, double hi) {
    constexpr double inf = std::numeric_limits<double>::infinity();
    const double bad[] = {std::nan(""), inf,  -inf, 1e308, -1e308, 5e-324, 0.0,
                          -0.0,         -1.0, lo,   hi,    std::nextafter(lo, -inf),
                          std::nextafter(hi, inf)};
    if (unit() < damage) return bad[rng() % (sizeof bad / sizeof *bad)];
    return lo + unit() * (hi - lo);
}

int64_t index(int64_t count) {
    const int64_t bad[] = {-1, count, INT64_MAX, INT64_MIN, 1LL << 32};
    if (unit() < damage) return bad[rng() % 5];
    return static_cast<int64_t>(rng() % count);
}

Room room() {
    Room r{value(4, 100), value(2, 5),     value(1, 500), value(1e5, 5e7),
           value(0.1, 15), value(0.05, 1), {},            {},
           index(4)};
    for (double& w : r.fan_w) w = value(0, 300);
    for (double& v : r.fan_speed_ms) v = value(0, 2);
    return r;
}
Hour hour() {
    return {value(-10, 55), value(1, 100), value(0, 1400), value(0, 15),
            value(0, 24),   index(3),      index(2)};
}
Preference preference() {
    return {{value(20, 34), value(20, 34), value(20, 34)},
            value(0.5, 4),
            value(0, 3),
            value(0, 3),
            index(4),
            index(2)};
}
Start start() {
    return {value(5, 50), value(1, 100), index(4), static_cast<double>(index(3)) / 2, index(2)};
}

// Vectors of exactly the documented size, so that any step outside is noticed.
template <class T, class Make>
std::vector<T> fill(int64_t count, const Make& make) {
    std::vector<T> all;
    all.reserve(static_cast<size_t>(count));
    for (int64_t i = 0; i < count; ++i) all.push_back(make());
    return all;
}

template <class T>
bool same(const std::vector<T>& a, const std::vector<T>& b) {
    return a.empty() || !std::memcmp(a.data(), b.data(), a.size() * sizeof(T));
}

void require(bool ok, const char* what, int64_t batch) {
    if (ok) return;
    std::fprintf(stderr, "batch %lld: %s\n", static_cast<long long>(batch), what);
    std::exit(1);
}

}  // namespace

int main(int argc, char** argv) {
    const int64_t batches = argc > 1 ? std::atoll(argv[1]) : 1000;
    int64_t solved = 0, refused = 0;
    for (int64_t batch = 0; batch < batches; ++batch) {
        rng.seed(static_cast<uint64_t>(batch));
        const double shares[] = {0, 0.002, 0.02, 0.5};
        damage = shares[batch % 4];
        const int64_t count = static_cast<int64_t>(rng() % 40);
        const int64_t horizon = 1 + static_cast<int64_t>(rng() % MAX_HOURS);
        const int64_t width = 1 + static_cast<int64_t>(rng() % (batch % 16 ? 12 : MAX_BEAM));
        const int64_t people = static_cast<int64_t>(rng() % (MAX_PEOPLE + 1));  // 0: one person
        const double fairness = unit();
        const auto rooms = fill<Room>(count, room);
        const auto hours = fill<Hour>(count * horizon, hour);
        const auto starts = fill<Start>(count, start);
        const auto likes = fill<Preference>(count * (people ? people : 1), preference);
        const auto doing = fill<int64_t>(count * horizon * people, [] { return index(3); });

        std::vector<Action> schedules[2];
        std::vector<Result> results[2];
        std::vector<double> discomfort[2];
        for (int run = 0; run < 2; ++run) {
            schedules[run].resize(static_cast<size_t>(count * horizon));
            results[run].resize(static_cast<size_t>(count));
            discomfort[run].resize(static_cast<size_t>(count * people));
            if (!count) continue;
            const int64_t threads = run ? 4 : 1;
            const int64_t status =
                people ? hostel_plan_shared_batch(rooms.data(), hours.data(), likes.data(),
                                                  doing.data(), starts.data(), count, horizon,
                                                  people, fairness, width, threads,
                                                  schedules[run].data(), discomfort[run].data(),
                                                  results[run].data())
                       : hostel_plan_batch(rooms.data(), hours.data(), likes.data(),
                                           starts.data(), count, horizon, width, threads,
                                           schedules[run].data(), results[run].data());
            require(status == OK, "the call was refused", batch);
        }
        require(same(schedules[0], schedules[1]) && same(results[0], results[1]) &&
                    same(discomfort[0], discomfort[1]),
                "the number of threads changed the answer", batch);
        for (const Action& a : schedules[0])
            require(a.fan >= 0 && a.fan <= 3 && a.half_windows >= 0 && a.half_windows <= 2 &&
                        (a.curtain == 0 || a.curtain == 1),
                    "impossible action", batch);
        for (const Result& r : results[0]) {
            const bool ok = r.status == OK;
            require(ok ? std::isfinite(r.cost) && r.lower_bound <= r.cost : std::isnan(r.cost),
                    "the cost does not fit the status", batch);
            ++(ok ? solved : refused);
        }
    }
    std::printf("%lld batches, %lld rooms planned, %lld refused\n",
                static_cast<long long>(batches), static_cast<long long>(solved),
                static_cast<long long>(refused));
    return 0;
}
