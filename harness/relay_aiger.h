// Binary, combinational AIGER adapter for relay's internal graphs. The
// independent Python verifier remains authoritative for all exported graphs.
#pragma once
#include <charconv>
#include <chrono>
#include <string>
#include <string_view>

#include <algorithm>
#include <numeric>
#include <stdexcept>
#include <vector>
#include <unordered_map>

using Ids = std::vector<int>;
using Clock = std::chrono::steady_clock;

struct Gate { int a, b; };
struct Expr { int x, y = -1, phase = 0; };
struct Move {
    int u = 0;
    Expr first{};
    int outer = -1, v = 0;
    Expr second{};
    // A shared product optionally feeds an inverted-input extension.
    // Endpoint expressions can refer to these new nodes by their dense IDs.
    Expr product{};
    int extension = -1;
};
struct Circuit {
    int inputs = 0;
    std::vector<Gate> gates;
    Ids roots;

    Circuit() = default;

    Circuit(const char* data, size_t size) {
        std::string_view rest(data,size);
        auto number = [&](char sep) {
            unsigned v;
            auto [p,err] = std::from_chars(rest.data(),rest.data()+rest.size(),v);
            if (err != std::errc{} || p == rest.data()+rest.size() || *p != sep || v > 1000000)
                throw std::invalid_argument("AIGER number");
            rest.remove_prefix(p-rest.data()+1);
            return int(v);
        };
        if (rest.substr(0,4) != "aig ") throw std::invalid_argument("magic");
        rest.remove_prefix(4);
        int max = number(' ');
        inputs = number(' ');
        int latches = number(' '), outputs = number(' '), ands = number('\n');
        if (inputs > 20 || latches || outputs < 1 || outputs > 256 ||
            ands > 100000 || max != inputs+ands) throw std::invalid_argument("dimensions");
        for (int i = 0; i < outputs; ++i) {
            int x = number('\n');
            if (x/2 > max) throw std::invalid_argument("root");
            roots.push_back(x);
        }
        auto delta = [&]() {
            int v = 0;
            for (int shift = 0; shift <= 14 && !rest.empty(); shift += 7) {
                unsigned char byte = rest.front();
                rest.remove_prefix(1);
                v |= (byte & 127) << shift;
                if (byte < 128) return v;
            }
            throw std::invalid_argument("delta");
        };
        gates.resize(max+1);
        for (int k = inputs+1; k <= max; ++k) {
            int a = 2*k - delta(), b = a - delta();
            if (b < 0 || a >= 2*k) throw std::invalid_argument("fanins");
            gates[k] = {a,b};
        }
    }

    // Substitute both roots simultaneously, preserving complemented edges.
    void replace(const Move& m) {
        auto add = [&](int a, int b) {
            int x = 2*int(gates.size());
            gates.push_back({a,b});
            return x;
        };
        auto expr = [&](Expr e) { return e.y < 0 ? e.x : add(e.x,e.y); };
        int count = gates.size();
        if (m.product.y >= 0) {
            int base = expr(m.product);
            if (m.extension >= 0) add(m.extension,base^1);
        }
        int u = expr(m.first);
        if (m.outer >= 0) u = add(m.outer,u^1);
        u ^= m.first.phase;
        int v = m.v ? expr(m.second)^m.second.phase : 0;
        auto sub = [&](int x) {
            if (x/2 == m.u) return u ^ (x&1);
            if (m.v && x/2 == m.v) return v ^ (x&1);
            return x;
        };
        for (int k = inputs+1; k < count; ++k) {
            gates[k].a = sub(gates[k].a);
            gates[k].b = sub(gates[k].b);
        }
        for (auto& x : roots) x = sub(x);
    }

    // Number only live logic, in iterative DFS postorder. Negative IDs
    // mark active nodes and catch accidental feedback after a rewrite.
    std::string encode(int& area, int& depth, bool merge_products = false) const {
        std::unordered_map<uint64_t,int> shared;
        Ids ids(gates.size()), levels(gates.size());
        std::iota(ids.begin(),ids.begin()+inputs+1,0);
        std::string body;
        auto delta = [&](int x) {
            while (x >= 128) {
                body += char((x & 127) | 128);
                x >>= 7;
            }
            body += char(x);
        };
        auto lit = [&](int x){ return 2*ids[x/2] + (x&1); };
        area = depth = 0;
        for (int root : roots) {
            Ids stack{root/2};
            while (!stack.empty()) {
                int k = stack.back();
                stack.pop_back();
                if (k >= 0) {
                    if (k <= inputs || ids[k] > 0) continue;
                    if (ids[k] < 0) throw std::invalid_argument("cycle");
                    ids[k] = -1;
                    stack.push_back(-k);
                    stack.push_back(gates[k].a/2);
                    stack.push_back(gates[k].b/2);
                } else {
                    k = -k;
                    auto [a,b] = gates[k];
                    levels[k] = 1 + std::max(levels[a/2],levels[b/2]);
                    int x = lit(a), y = lit(b);
                    if (x < y) std::swap(x,y);
                    if (merge_products) {
                        uint64_t key = (uint64_t(x)<<32) | uint32_t(y);
                        auto [it, inserted] = shared.emplace(key,inputs+area+1);
                        if (!inserted) {
                            ids[k] = it->second;
                            continue;
                        }
                    }
                    ids[k] = inputs + ++area;
                    delta(2*ids[k]-x);
                    delta(x-y);
                }
            }
            depth = std::max(depth,levels[root/2]);
        }
        std::string text = "aig " + std::to_string(inputs+area) + " " + std::to_string(inputs)
            + " 0 " + std::to_string(roots.size()) + " " + std::to_string(area) + "\n";
        for (int x : roots) text += std::to_string(lit(x))+"\n";
        return text + body;
    }
};
