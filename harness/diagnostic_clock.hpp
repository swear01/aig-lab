#pragma once

#include <chrono>
#include <climits>
#include <cstdio>
#include <cstdlib>
#include <ctime>
#include <string>

namespace meter {
inline int fixed = [] {
    const char* text = std::getenv("AIG_TRACE_STEPS");
    if (!text) return 0;
    char* end = nullptr;
    long value = std::strtol(text, &end, 10);
    if (*end || value <= 0 || value > INT_MAX) std::abort();
    return int(value);
}();
inline unsigned long long candidates = 0;
inline double cpu() { return double(std::clock()) / CLOCKS_PER_SEC; }

template <class Net> void candidate(int root, int x, int base, const Net& net) {
    ++candidates;
    if (!fixed) return;
    std::fprintf(stderr, "C %d %d %d", root, x, net.N() - base);
    for (int i = base; i < net.N(); ++i)
        std::fprintf(stderr, " %d,%d", net.g[i].a, net.g[i].b);
    std::fputc('\n', stderr);
}

template <class Net> void improvement(const Net& net, int step) {
    if (fixed || !std::getenv("AIG_TIMELINE")) return;
    auto file = std::string(std::getenv("AIG_TIMELINE")) + "-" + std::to_string(step) + ".aag";
    FILE* f = std::fopen(file.c_str(), "wb");
    if (!f) std::abort();
    std::fprintf(f, "%.9f\n", cpu());
    net.write(f);
    if (std::fclose(f)) std::abort();
}

template <class Net> void state(int step, int r, int slack, int hits, int age, const Net& net) {
    if (fixed) {
        std::fprintf(stderr, "S %d %d %d %d %d\n", step, r, slack, hits, age);
        net.write(stderr);
    }
}
}
