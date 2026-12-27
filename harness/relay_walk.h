// Random walk of single-gate resynthesis on one resident graph.
//
// Each step picks a gate and looks for zero to three gates over existing signals that may replace
// it. The best replacement is applied at once if the graph does not grow beyond the allowance, so
// equal-size changes keep the walk moving. Three things make a step cheap:
//
// - Sampled search, complete check. Every signal has a short table over sampled input patterns,
//   and the search reads only those. A replacement is then checked on all input patterns. The
//   patterns that refute it join the sample, so the same mistake is not proposed again.
// - Observability by dominators. A flip of gate k reaches the outputs only through its immediate
//   dominator d, so care(k) = (patterns where the flip of k flips d) & care(d). Only the gates
//   between k and d are simulated, and care tables are kept until the graph changes.
// - Pairs are matched by bit matrices: for each sampled pattern, the set of factors that allow it.
#pragma once
#include <cmath>
#include <cstdint>
#include <cstdlib>
#include <cstring>
#include <memory>
#include <random>

#include "relay_aiger.h"

namespace walk {
using u64 = uint64_t;

struct Settings {
    int steps, growth, divisors, factors, outer, checks, selectors;
    double uphill, seconds;
};

struct Free { void operator()(void* p) const { std::free(p); } };

class Walk {
    // Words of a sampled table; the first FOUND hold patterns that refuted a replacement.
    static constexpr int SAMPLE = 64, FOUND = 16, BLOCK = 32;
    int n, total, words;            // words of a complete and of a sampled table
    bool exact;                     // the sample is the complete table
    // Nodes: constant, inputs, gates in topological order.
    struct Graph {
        Ids a, b, level, slot, outs;
        std::vector<u64> hash;
        int size() const { return int(a.size()); }
    } g;
    int cap;                        // required depth
    Settings set;
    std::mt19937_64 rng;
    Clock::time_point end;

    // ---- tables ----------------------------------------------------------------------------
    std::vector<std::unique_ptr<u64, Free>> chunks;
    std::vector<u64*> small, large;  // sampled and complete table of each slot
    Ids refs, unused;
    u64* allocate(size_t count) {
        u64* p = static_cast<u64*>(std::aligned_alloc(64, (count * 8 + 63) / 64 * 64));
        if (!p) throw std::bad_alloc();
        chunks.emplace_back(p);
        return p;
    }
    int get() {
        if (unused.empty()) {
            const size_t count = 64;
            u64 *p = allocate(count * words), *q = exact ? p : allocate(count * total);
            for (size_t i = 0; i < count; ++i) {
                small.push_back(p + i * words); large.push_back(q + i * total);
                refs.push_back(0);
                unused.push_back(int(small.size()) - 1);
            }
        }
        int s = unused.back();
        unused.pop_back();
        refs[s] = 1;
        return s;
    }
    void drop(int s) { if (!--refs[s]) unused.push_back(s); }
    const u64* tab(int k) const { return small[g.slot[k]]; }
    const u64* whole(int k) const { return large[g.slot[k]]; }

    Ids drawn;                      // the word of the complete table behind each sampled word at first
    int found = 0;                  // patterns added since
    void sample(int s) {
        if (!exact) for (int w = 0; w < words; ++w) small[s][w] = large[s][drawn[w]];
    }
    void learn(unsigned p) {
        const int i = found++ % (FOUND * 64);
        for (int k = 0; k < g.size(); ++k) {
            u64 bit = whole(k)[p >> 6] >> (p & 63) & 1, &w = small[g.slot[k]][i >> 6];
            w = (w & ~(1ull << (i & 63))) | bit << (i & 63);
        }
        cared.assign(g.size(), 0);
    }
    u64 digest(const u64* t) const {
        u64 flip = 0 - (t[0] & 1), lane[8], x = 0x9e3779b97f4a7c15ull;
        for (int i = 0; i < 8; ++i) lane[i] = (i + 1) * 0xc2b2ae3d27d4eb4full;
        int w = 0;
        for (; w + 8 <= total; w += 8)
            for (int i = 0; i < 8; ++i) {
                u64 v = lane[i] ^ t[w + i] ^ flip;
                lane[i] = (v & 0xffffffffull) * 0xfe5cd6a5ull + (v >> 32);
            }
        auto mix = [&](u64 v) { x = (x ^ v) * 0xff51afd7ed558ccdull; x ^= x >> 32; };
        for (; w < total; ++w) mix(t[w] ^ flip);
        for (u64 v : lane) mix(v);
        return x;
    }

    // Open addressing from u64 to int, emptied in constant time.
    struct Flat {
        struct Entry { u64 key; int value; unsigned round; };
        std::vector<Entry> entries = std::vector<Entry>(1 << 12);
        unsigned round = 1;
        size_t used = 0;
        void clear() {
            used = 0;
            if (!++round) { std::fill(entries.begin(), entries.end(), Entry()); round = 1; }
        }
        Entry& slot(u64 key) {
            for (size_t i = (key * 0x9e3779b97f4a7c15ull) >> 20;; ++i) {
                Entry& e = entries[i & (entries.size() - 1)];
                if (e.round != round || e.key == key) return e;
            }
        }
        int* find(u64 key) { Entry& e = slot(key); return e.round == round ? &e.value : nullptr; }
        void add(u64 key, int value) {
            if (2 * used >= entries.size()) {
                std::vector<Entry> old(2 * entries.size());
                std::swap(old, entries);
                for (const Entry& e : old) if (e.round == round) slot(e.key) = e;
            }
            Entry& e = slot(key);
            if (e.round != round) { e = {key, value, round}; ++used; }
        }
    } strash, byhash, matches;

    // ---- replacement -----------------------------------------------------------------------
    // Up to three new gates. Operands are node literals, or -1-t (complement -4-t) for new gate t.
    struct Move {
        int gates = 0, arg[3][2] = {}, root = 0, gain = 0;
    };
    static int fresh(int t, int inv = 0) { return -1 - t - 4 * inv; }

    Graph h;
    Ids map;
    int push(int a, int b, int level, int slot, u64 hash) {
        h.a.push_back(a); h.b.push_back(b); h.level.push_back(level);
        h.slot.push_back(slot); h.hash.push_back(hash);
        byhash.add(hash, h.size() - 1);
        return 2 * (h.size() - 1);
    }
    // old: gate of g with these operands and an unchanged function, or -1.
    int land(int x, int y, int old) {
        if (x < y) std::swap(x, y);
        if (!y || x == (y ^ 1)) return 0;
        if (y == 1 || x == y) return x;
        u64 key = u64(x) << 32 | unsigned(y);
        if (int* known = strash.find(key)) return *known;
        int level = 1 + std::max(h.level[x >> 1], h.level[y >> 1]), slot;
        u64 hash;
        if (old >= 0) {
            slot = g.slot[old]; hash = g.hash[old];
            ++refs[slot];
        } else {
            slot = get();
            u64* t = large[slot];
            const int u = h.slot[x >> 1], v = h.slot[y >> 1];
            const u64 *p = large[u], *q = large[v];
            u64 fp = 0 - u64(x & 1), fq = 0 - u64(y & 1);
            for (int w = 0; w < total; ++w) t[w] = (p[w] ^ fp) & (q[w] ^ fq);
            if (!exact) for (int w = 0; w < words; ++w) small[slot][w] = (small[u][w] ^ fp) & (small[v][w] ^ fq);
            hash = digest(t);
        }
        int lit = -1;
        if (int* found = byhash.find(hash)) {
            const u64 *t = large[slot], *o = large[h.slot[*found]];
            u64 flip = 0 - ((t[0] ^ o[0]) & 1);
            int w = 0;
            while (w < total && (t[w] ^ flip) == o[w]) ++w;
            if (w == total) {
                if (h.level[*found] <= level) lit = 2 * *found + int(flip & 1);
                else *found = h.size();  // the shallower copy is pushed below
            }
        }
        if (lit >= 0) drop(slot);
        else lit = push(x, y, level, slot, hash);
        strash.add(key, lit);
        return lit;
    }
    std::vector<char> clean;
    const Move* move = nullptr;
    int at = -1;
    int copy(int k) {
        if (map[k] >= 0) return map[k];
        if (k == at) {
            int made[3];
            auto operand = [&](int x) {
                if (x >= 0) return copy(x >> 1) ^ (x & 1);
                int t = -1 - x;
                return made[t & 3] ^ (t >> 2);
            };
            for (int i = 0; i < move->gates; ++i) {
                int x = operand(move->arg[i][0]), y = operand(move->arg[i][1]);
                made[i] = land(x, y, -1);
            }
            int r = operand(move->root);
            clean[k] = same(k, r);
            return map[k] = r;
        }
        int x = copy(g.a[k] >> 1) ^ (g.a[k] & 1), y = copy(g.b[k] >> 1) ^ (g.b[k] & 1);
        bool kept = clean[g.a[k] >> 1] && clean[g.b[k] >> 1];
        int r = land(x, y, kept ? k : -1);
        clean[k] = kept || same(k, r);
        return map[k] = r;
    }
    bool same(int k, int r) const {
        if (h.hash[r >> 1] != g.hash[k]) return false;
        const u64 *p = large[h.slot[r >> 1]], *q = whole(k);
        u64 flip = 0 - u64(r & 1);
        for (int w = 0; w < total; ++w) if ((p[w] ^ flip) != q[w]) return false;
        return true;
    }
    void begin() {
        strash.clear(); byhash.clear();
        h = Graph();
    }
    // Drop gates that reach no output.
    Graph finish() {
        int m = h.size();
        std::vector<char> used(m, 0);
        for (int x : h.outs) used[x >> 1] = 1;
        for (int k = m - 1; k > n; --k) if (used[k]) used[h.a[k] >> 1] = used[h.b[k] >> 1] = 1;
        Graph r;
        Ids id(m, 0);
        for (int k = 0; k < m; ++k) {
            if (k > n && !used[k]) { drop(h.slot[k]); continue; }
            id[k] = r.size();
            r.a.push_back(2 * id[h.a[k] >> 1] + (h.a[k] & 1));
            r.b.push_back(2 * id[h.b[k] >> 1] + (h.b[k] & 1));
            r.level.push_back(h.level[k]); r.slot.push_back(h.slot[k]); r.hash.push_back(h.hash[k]);
        }
        for (int x : h.outs) r.outs.push_back(2 * id[x >> 1] + (x & 1));
        return r;
    }
    Graph rewrite(int k, const Move& m) {
        begin();
        map.assign(g.size(), -1); clean.assign(g.size(), 0);
        for (int i = 0; i <= n; ++i) {
            ++refs[g.slot[i]];
            map[i] = push(0, 0, 0, g.slot[i], g.hash[i]);
            clean[i] = 1;
        }
        at = k; move = &m;
        for (int x : g.outs) h.outs.push_back(copy(x >> 1) ^ (x & 1));
        return finish();
    }
    void release(Graph& x) { for (int s : x.slot) drop(s); x = Graph(); }

    // ---- analysis --------------------------------------------------------------------------
    Ids required, users, idom, rank;
    std::vector<u64> cares;         // by node, words each
    std::vector<char> cared, above, changed;
    void analyse() {
        int m = g.size(), sink = m;
        required.assign(m, cap); users.assign(m, 0);
        idom.assign(m + 1, -1); rank.assign(m + 1, 0);
        auto meet = [&](int k, int d) {
            if (idom[k] < 0) { idom[k] = d; return; }
            int c = idom[k];
            while (c != d) { if (rank[c] >= rank[d]) c = idom[c]; else d = idom[d]; }
            idom[k] = c;
        };
        idom[sink] = sink;
        for (int x : g.outs) { ++users[x >> 1]; meet(x >> 1, sink); }
        for (int k = m - 1; k > n; --k) {
            rank[k] = rank[idom[k]] + 1;
            for (int x : {g.a[k] >> 1, g.b[k] >> 1}) {
                required[x] = std::min(required[x], required[k] - 1);
                ++users[x];
                meet(x, k);
            }
        }
        cared.assign(m, 0);
        cares.resize(size_t(m) * words);
    }
    void adopt(Graph& x) { release(g); g = std::move(x); analyse(); }

    std::vector<u64> flipped;
    const u64* care(int k) {
        u64* out = &cares[size_t(k) * words];
        if (cared[k]) return out;
        cared[k] = 1;
        int d = idom[k], last = d == g.size() ? g.size() - 1 : d;
        const u64* outer = d == g.size() ? nullptr : care(d);
        struct Step { int x, y; const u64 *p, *q, *old; u64 fp, fq; };
        static thread_local std::vector<Step> cone;
        static thread_local Ids place, ends;
        cone.clear(); place.assign(g.size(), -1); ends.clear();
        place[k] = 0;
        cone.push_back({-1, -1, nullptr, nullptr, tab(k), 0, 0});
        for (int j = k + 1; j <= last; ++j) {
            int x = g.a[j], y = g.b[j];
            if (place[x >> 1] < 0 && place[y >> 1] < 0) continue;
            place[j] = int(cone.size());
            cone.push_back({place[x >> 1], place[y >> 1], tab(x >> 1), tab(y >> 1), tab(j),
                            0 - u64(x & 1), 0 - u64(y & 1)});
        }
        if (outer) ends.push_back(place[d]);
        else for (int x : g.outs) if (place[x >> 1] >= 0) ends.push_back(place[x >> 1]);
        std::sort(ends.begin(), ends.end());
        ends.erase(std::unique(ends.begin(), ends.end()), ends.end());
        int m = int(cone.size());
        flipped.resize(size_t(m) * BLOCK); changed.resize(m);
        for (int from = 0; from < words; from += BLOCK) {
            int len = std::min(BLOCK, words - from);
            u64 any = 0;
            if (outer) for (int w = 0; w < len; ++w) any |= outer[from + w];
            else any = 1;
            if (!any) { std::memset(out + from, 0, len * 8); continue; }
            for (int w = 0; w < len; ++w) flipped[w] = ~cone[0].old[from + w];
            changed[0] = 1;
            for (int j = 1; j < m; ++j) {
                const Step& s = cone[j];
                bool cx = s.x >= 0 && changed[s.x], cy = s.y >= 0 && changed[s.y];
                changed[j] = 0;
                if (!cx && !cy) continue;
                const u64* p = cx ? &flipped[size_t(s.x) * BLOCK] : s.p + from;
                const u64* q = cy ? &flipped[size_t(s.y) * BLOCK] : s.q + from;
                const u64* o = s.old + from;
                u64 *r = &flipped[size_t(j) * BLOCK], diff = 0;
                for (int w = 0; w < len; ++w) {
                    r[w] = (p[w] ^ s.fp) & (q[w] ^ s.fq);
                    diff |= r[w] ^ o[w];
                }
                changed[j] = diff != 0;
            }
            u64 c[BLOCK] = {};
            for (int j : ends) if (changed[j]) {
                const u64 *p = &flipped[size_t(j) * BLOCK], *o = cone[j].old + from;
                for (int w = 0; w < len; ++w) c[w] |= p[w] ^ o[w];
            }
            for (int w = 0; w < len; ++w) out[from + w] = outer ? c[w] & outer[from + w] : c[w];
        }
        return out;
    }

    // ---- resynthesis of one gate -----------------------------------------------------------
    // Sampled patterns that must be 1 or 0, and the words with any of them.
    struct Care { std::vector<u64> on, off; Ids list; } need, rest;
    Ids pool, up, down, up2, down2;
    // up: literals that are 1 on every on-pattern. down: literals that are 0 on every off-pattern.
    void classify(const Care& c, int level, Ids& one, Ids& zero) {
        one.clear(); zero.clear();
        const u64 *on = c.on.data(), *off = c.off.data();
        for (int d : pool) {
            if (g.level[d] > level) continue;
            const u64* t = tab(d);
            u64 v0 = 0, v1 = 0, v2 = 0, v3 = 0;
            for (int from = 0; from < words; from += 8) {
                for (int i = from, to = std::min(words, from + 8); i < to; ++i) {
                    v0 |= on[i] & ~t[i]; v1 |= on[i] & t[i];
                    v2 |= off[i] & t[i]; v3 |= off[i] & ~t[i];
                }
                if (v0 && v1 && v2 && v3) break;
            }
            if (!v0) one.push_back(2 * d);
            if (!v1) one.push_back(2 * d + 1);
            if (!v2) zero.push_back(2 * d);
            if (!v3) zero.push_back(2 * d + 1);
        }
    }

    static void transpose(u64 m[64]) {
        u64 mask = 0x00000000ffffffffull;
        for (int j = 32; j; j >>= 1, mask ^= mask << j)
            for (int k = 0; k < 64; k = ((k | j) + 1) & ~j) {
                u64 t = ((m[k] >> j) ^ m[k | j]) & mask;
                m[k] ^= t << j;
                m[k | j] ^= t;
            }
    }
    // Pairs with x & y = 0 on the off set (conjunction), or x | y = 1 on the on set.
    // For each factor, `open` marks patterns it leaves to its partner; two factors fit if no
    // pattern is open in both.
    std::vector<u64> open, allow;
    template <class F> void pairs(const Care& c, Ids& list, bool conjunction, F found) {
        if (int(list.size()) > set.factors) {
            for (int i = 0; i < set.factors; ++i) std::swap(list[i], list[i + rng() % (list.size() - i)]);
            list.resize(set.factors);
        }
        const int count = int(list.size()), blocks = (count + 63) / 64;
        if (count < 2) return;
        const std::vector<u64>& target = conjunction ? c.off : c.on;
        constexpr int PICK = 4;
        int pick[PICK], used = 0;
        std::pair<int, int> top[PICK];
        // The sampled words with the most relevant patterns reject the most pairs.
        for (int i = 0; i < int(target.size()); ++i) {
            int bits = __builtin_popcountll(target[i]);
            if (!bits) continue;
            int j = used < PICK ? used++ : PICK;
            if (j == PICK) { if (bits <= top[PICK - 1].first) continue; j = PICK - 1; }
            for (; j > 0 && top[j - 1].first < bits; --j) top[j] = top[j - 1];
            top[j] = {bits, i};
        }
        for (int i = 0; i < used; ++i) pick[i] = top[i].second;
        open.assign(size_t(count) * PICK, 0);
        allow.assign(size_t(PICK) * 64 * blocks, 0);
        u64 block[64];
        for (int p = 0; p < used; ++p) {
            for (int i = 0; i < count; ++i) {
                u64 v = tab(list[i] >> 1)[pick[p]] ^ (0 - u64(list[i] & 1));
                open[size_t(i) * PICK + p] = target[pick[p]] & (conjunction ? v : ~v);
            }
            for (int q = 0; q < blocks; ++q) {
                for (int i = 0; i < 64; ++i)
                    block[i] = 64 * q + i < count ? ~open[size_t(64 * q + i) * PICK + p] : 0;
                transpose(block);
                for (int bit = 0; bit < 64; ++bit) allow[(size_t(p) * 64 + bit) * blocks + q] = block[bit];
            }
        }
        static thread_local std::vector<u64> fit;
        fit.resize(blocks);
        for (int i = 1; i < count; ++i) {
            // Partners with a smaller index.
            for (int q = 0; q < blocks; ++q)
                fit[q] = 64 * (q + 1) <= i ? ~0ull : 64 * q < i ? (1ull << (i & 63)) - 1 : 0;
            bool some = true;
            for (int p = 0; p < used && some; ++p)
                for (u64 bits = open[size_t(i) * PICK + p]; bits && some; bits &= bits - 1) {
                    const u64* row = &allow[(size_t(p) * 64 + __builtin_ctzll(bits)) * blocks];
                    u64 left = 0;
                    for (int q = 0; q < blocks; ++q) left |= fit[q] &= row[q];
                    some = left != 0;
                }
            if (!some) continue;
            for (int q = 0; q < blocks; ++q)
                for (u64 bits = fit[q]; bits; bits &= bits - 1) {
                    int j = 64 * q + __builtin_ctzll(bits), x = list[i], y = list[j];
                    const u64 *s = tab(x >> 1), *t = tab(y >> 1);
                    // fs, ft: complement where that shows the open patterns.
                    u64 fs = 0 - u64((x & 1) ^ !conjunction), ft = 0 - u64((y & 1) ^ !conjunction);
                    u64 both = 0;
                    for (int w = 0; w < words && !both; w += 8)
                        for (int v = w, to = std::min(words, w + 8); v < to; ++v)
                            both |= target[v] & (s[v] ^ fs) & (t[v] ^ ft);
                    if (!both && !found(x, y)) return;
                }
        }
    }

    Move best;
    int ties = 0, floor = 0;
    // Gates freed when node k is replaced and the kept nodes stay.
    int freed(int k, const int* keep, int nkeep) {
        static thread_local Ids touched, stack;
        touched.clear(); stack.assign(1, k);
        int count = 0;
        for (int i = 0; i < nkeep; ++i) users[keep[i]] += 1 << 20;
        while (!stack.empty()) {
            int x = stack.back();
            stack.pop_back(); ++count;
            for (int y : {g.a[x] >> 1, g.b[x] >> 1}) {
                touched.push_back(y);
                if (!--users[y] && y > n) stack.push_back(y);
            }
        }
        for (int y : touched) ++users[y];
        for (int i = 0; i < nkeep; ++i) users[keep[i]] -= 1 << 20;
        return count;
    }
    void offer(Move m, int k) {
        int keep[6], count = 0;
        for (int i = 0; i < m.gates; ++i) for (int x : m.arg[i]) if (x >= 0) keep[count++] = x >> 1;
        if (!m.gates) keep[count++] = m.root >> 1;
        m.gain = freed(k, keep, count) - m.gates;
        if (m.gain < floor) return;
        if (floor < 0) m.gain = 0;  // uphill step: any allowed change is as good
        if (!ties || m.gain > best.gain) { best = m; ties = 1; }
        else if (m.gain == best.gain && !(rng() % ++ties)) best = m;
    }
    u64 word(int lit, int w) const { return tab(lit >> 1)[w] ^ (0 - u64(lit & 1)); }

    bool resynthesize(int k) {
        ties = 0;
        const u64 *c = care(k), *t = tab(k);
        need.on.resize(words); need.off.resize(words); need.list.clear();
        u64 on = 0, off = 0;
        for (int w = 0; w < words; ++w) {
            need.on[w] = c[w] & t[w]; need.off[w] = c[w] & ~t[w];
            on |= need.on[w]; off |= need.off[w];
            if (c[w]) need.list.push_back(w);
        }
        if (!on || !off) { best = Move(); best.root = on != 0; best.gain = 1; ties = 1; return true; }
        const int limit = required[k];
        above.assign(g.size(), 0);
        above[k] = 1;
        pool.clear();
        for (int d = 1; d < g.size(); ++d) {
            if (d > k) above[d] = above[g.a[d] >> 1] || above[g.b[d] >> 1];
            if (!above[d] && g.level[d] <= limit) pool.push_back(d);
        }
        if (int(pool.size()) > set.divisors) {
            for (int i = 0; i < set.divisors; ++i) std::swap(pool[i], pool[i + rng() % (pool.size() - i)]);
            pool.resize(set.divisors);
            std::sort(pool.begin(), pool.end());
        }
        classify(need, limit, up, down);
        // Both lists are sorted by literal.
        for (size_t i = 0, j = 0; i < up.size(); ++i) {
            while (j < down.size() && down[j] < up[i]) ++j;
            if (j < down.size() && down[j] == up[i]) { Move m; m.root = up[i]; offer(m, k); }
        }
        if (ties || limit < 1) return ties;
        auto shallow = [&](Ids& v, int level) {
            v.erase(std::remove_if(v.begin(), v.end(), [&](int x) { return g.level[x >> 1] > level; }), v.end());
        };
        shallow(up, limit - 1); shallow(down, limit - 1);
        up2 = up; down2 = down;
        int left = set.checks;
        pairs(need, up2, true, [&](int x, int y) {
            if ((x == g.a[k] && y == g.b[k]) || (x == g.b[k] && y == g.a[k])) return true;
            Move m;
            m.gates = 1; m.arg[0][0] = x; m.arg[0][1] = y; m.root = fresh(0);
            offer(m, k);
            return --left > 0;
        });
        left = set.checks;
        pairs(need, down2, false, [&](int x, int y) {
            Move m;
            m.gates = 1; m.arg[0][0] = x ^ 1; m.arg[0][1] = y ^ 1; m.root = fresh(0, 1);
            offer(m, k);
            return --left > 0;
        });
        if (limit < 2) return ties;
        const int room = freed(k, nullptr, 0);
        if (room - 2 >= floor) outer(k, limit);
        if (room - 3 >= floor) { exclusive(k, limit); selected(k, limit); }
        return ties;
    }
    // p & (x | y), p & x & y and their duals: fix p, then solve the rest.
    void outer(int k, int limit) {
        for (int side = 0; side < 2; ++side) {
            Ids& list = side ? down : up;
            for (int t = 0; t < set.outer && t < int(list.size()); ++t) {
                std::swap(list[t], list[t + rng() % (list.size() - t)]);
                const int p = list[t];
                rest.on.assign(words, 0); rest.off.assign(words, 0); rest.list.clear();
                u64 useful = 0;
                for (int w : need.list) {
                    u64 x = word(p, w), a = need.on[w], b = need.off[w];
                    if (side) { useful |= a & x; a &= ~x; }
                    else { useful |= b & ~x; b &= x; }
                    rest.on[w] = a; rest.off[w] = b;
                    if (a | b) rest.list.push_back(w);
                }
                if (!useful) continue;
                classify(rest, limit - 2, up2, down2);
                for (int inner = 0; inner < 2; ++inner) {
                    int left = set.checks;
                    pairs(rest, inner ? down2 : up2, !inner, [&](int x, int y) {
                        Move m;
                        m.gates = 2;
                        m.arg[0][0] = x ^ inner; m.arg[0][1] = y ^ inner;
                        m.arg[1][0] = p ^ side; m.arg[1][1] = fresh(0, inner ^ side);
                        m.root = fresh(1, side);
                        offer(m, k);
                        return --left > 0;
                    });
                }
            }
        }
    }
    // x ^ y, by matching sampled care patterns and then checking all of them.
    void exclusive(int k, int limit) {
        struct Sample { int word, bit; } probe[64];
        u64 key = 0;
        for (int i = 0; i < 64; ++i) {
            int w = need.list[rng() % need.list.size()];
            u64 c = need.on[w] | need.off[w];
            for (int skip = int(rng() % __builtin_popcountll(c)); skip; --skip) c &= c - 1;
            int bit = __builtin_ctzll(c);
            key |= (need.on[w] >> bit & 1) << i;
            probe[i] = {w, bit};
        }
        matches.clear();
        int left = set.checks;
        for (int d : pool) {
            if (g.level[d] > limit - 2) continue;
            const u64* t = tab(d);
            u64 v = 0;
            for (int i = 0; i < 64; ++i) v |= (t[probe[i].word] >> probe[i].bit & 1) << i;
            for (int inv = 0; inv < 2 && left > 0; ++inv) {
                const int* other = matches.find(v ^ key ^ (0 - u64(inv)));
                if (!other) continue;
                --left;
                const u64 *s = tab(d), *o = tab(*other);
                bool ok = true;
                for (int w : need.list) {
                    u64 x = s[w] ^ o[w] ^ (0 - u64(inv));
                    if ((need.on[w] & ~x) | (need.off[w] & x)) { ok = false; break; }
                }
                if (!ok) continue;
                int x = 2 * d, y = 2 * *other + inv;
                Move m;
                m.gates = 3;
                m.arg[0][0] = x; m.arg[0][1] = y; m.arg[1][0] = x ^ 1; m.arg[1][1] = y ^ 1;
                m.arg[2][0] = fresh(0, 1); m.arg[2][1] = fresh(1, 1);
                m.root = fresh(2);
                offer(m, k);
            }
            matches.add(v, d);
        }
    }
    // s ? x : y for a few selectors s.
    void selected(int k, int limit) {
        for (int t = set.selectors; t > 0; --t) {
            int s = pool[rng() % pool.size()], leaf[2] = {-1, -1};
            if (g.level[s] > limit - 2) continue;
            for (int half = 0; half < 2; ++half) {
                rest.on.assign(words, 0); rest.off.assign(words, 0); rest.list.clear();
                u64 on = 0, off = 0;
                for (int w : need.list) {
                    u64 x = word(2 * s + half, w), a = need.on[w] & x, b = need.off[w] & x;
                    on |= a; off |= b;
                    rest.on[w] = a; rest.off[w] = b;
                    if (a | b) rest.list.push_back(w);
                }
                if (!on || !off) break;  // covered by the two-gate forms
                classify(rest, limit - 2, up2, down2);
                int count = 0;
                for (size_t i = 0, j = 0; i < up2.size(); ++i) {
                    while (j < down2.size() && down2[j] < up2[i]) ++j;
                    if (j < down2.size() && down2[j] == up2[i] && !(rng() % ++count)) leaf[half] = up2[i];
                }
                if (leaf[half] < 0) break;
            }
            if (leaf[0] < 0 || leaf[1] < 0) continue;
            Move m;
            m.gates = 3;
            m.arg[0][0] = 2 * s; m.arg[0][1] = leaf[0] ^ 1; m.arg[1][0] = 2 * s + 1; m.arg[1][1] = leaf[1] ^ 1;
            m.arg[2][0] = fresh(0, 1); m.arg[2][1] = fresh(1, 1);
            m.root = fresh(2);
            offer(m, k);
        }
    }

    // For tests: all factor pairs of gate k over the signals before it.
public:
    Ids factor_pairs(int k, bool conjunction) {
        const u64 *c = care(k), *t = tab(k);
        need.on.resize(words); need.off.resize(words);
        for (int w = 0; w < words; ++w) { need.on[w] = c[w] & t[w]; need.off[w] = c[w] & ~t[w]; }
        pool.clear();
        for (int d = 1; d < k; ++d) pool.push_back(d);
        classify(need, k, up, down);
        Ids all;
        pairs(need, conjunction ? up : down, conjunction, [&](int x, int y) { all.push_back(x); all.push_back(y); return true; });
        return all;
    }
private:

    // Whether the replacement keeps every output on every input pattern. Only blocks where the
    // gate itself changes are simulated. Patterns of the first failing block join the sample.
    bool holds(int k, const Move& m) {
        if (exact) return true;
        struct Step { int x, y; const u64 *p, *q, *old; u64 fp, fq; };
        static thread_local std::vector<Step> cone;
        static thread_local Ids place, ends;
        cone.clear();
        u64 made[3][BLOCK], now[BLOCK];
        for (int from = 0; from < total; from += BLOCK) {
            auto read = [&](int x, int w) {
                if (x >= 0) return whole(x >> 1)[from + w] ^ (0 - u64(x & 1));
                int t = -1 - x;
                return made[t & 3][w] ^ (0 - u64(t >> 2));
            };
            for (int i = 0; i < m.gates; ++i)
                for (int w = 0; w < BLOCK; ++w) made[i][w] = read(m.arg[i][0], w) & read(m.arg[i][1], w);
            u64 diff = 0;
            const u64* was = whole(k) + from;
            for (int w = 0; w < BLOCK; ++w) { now[w] = read(m.root, w); diff |= now[w] ^ was[w]; }
            if (!diff) continue;
            if (cone.empty()) {
                place.assign(g.size(), -1); ends.clear();
                place[k] = 0;
                cone.push_back({-1, -1, nullptr, nullptr, whole(k), 0, 0});
                for (int j = k + 1; j < g.size(); ++j) {
                    int x = g.a[j], y = g.b[j];
                    if (place[x >> 1] < 0 && place[y >> 1] < 0) continue;
                    place[j] = int(cone.size());
                    cone.push_back({place[x >> 1], place[y >> 1], whole(x >> 1), whole(y >> 1), whole(j),
                                    0 - u64(x & 1), 0 - u64(y & 1)});
                }
                for (int x : g.outs) if (place[x >> 1] >= 0) ends.push_back(place[x >> 1]);
                flipped.resize(std::max(flipped.size(), cone.size() * BLOCK));
                changed.resize(std::max(changed.size(), cone.size()));
            }
            std::memcpy(flipped.data(), now, sizeof now);
            changed[0] = 1;
            for (size_t j = 1; j < cone.size(); ++j) {
                const Step& s = cone[j];
                bool cx = s.x >= 0 && changed[s.x], cy = s.y >= 0 && changed[s.y];
                changed[j] = 0;
                if (!cx && !cy) continue;
                const u64* p = cx ? &flipped[size_t(s.x) * BLOCK] : s.p + from;
                const u64* q = cy ? &flipped[size_t(s.y) * BLOCK] : s.q + from;
                const u64* o = s.old + from;
                u64 *r = &flipped[j * BLOCK], delta = 0;
                for (int w = 0; w < BLOCK; ++w) {
                    r[w] = (p[w] ^ s.fp) & (q[w] ^ s.fq);
                    delta |= r[w] ^ o[w];
                }
                changed[j] = delta != 0;
            }
            u64 wrong[BLOCK] = {}, any = 0;
            for (int j : ends) if (changed[j])
                for (int w = 0; w < BLOCK; ++w) any |= wrong[w] |= flipped[size_t(j) * BLOCK + w] ^ cone[j].old[from + w];
            if (!any) continue;
            int left = 4;
            for (int w = 0, at = int(rng() % BLOCK); w < BLOCK && left; ++w, at = (at + 1) % BLOCK)
                if (wrong[at]) { learn(unsigned(from + at) << 6 | unsigned(__builtin_ctzll(wrong[at]))); --left; }
            return false;
        }
        return true;
    }

public:
    uint64_t tried = 0, taken = 0, gained = 0, refuted = 0;

    Walk(const Circuit& c, int depth, const Settings& s, u64 seed)
        : n(c.inputs), total(((1 << n) + 63) / 64), words(std::min(total, SAMPLE)), exact(total <= SAMPLE),
          cap(depth), set(s), rng(seed),
          end(Clock::now() + std::chrono::duration_cast<Clock::duration>(std::chrono::duration<double>(s.seconds))) {
        for (int w = 0; w < words; ++w) drawn.push_back(int(rng() % total));
        begin();
        Ids ids;
        for (int k = 0; k <= n; ++k) {
            int slot = get();
            u64* t = large[slot];
            u64 value = 0;
            // Inputs below six bits repeat their table to fill a word.
            if (k && k <= 6) for (int j = 0; j < 64; ++j) value |= u64(j >> (k - 1) & 1) << j;
            for (int w = 0; w < total; ++w) t[w] = k > 6 ? 0 - u64(w >> (k - 7) & 1) : value;
            sample(slot);
            ids.push_back(push(0, 0, 0, slot, digest(t)));
        }
        for (int k = n + 1; k < int(c.gates.size()); ++k) {
            auto [a, b] = c.gates[k];
            if (a < 0 || b < 0 || a / 2 >= k || b / 2 >= k) throw std::invalid_argument("gate");
            ids.push_back(land(ids[a >> 1] ^ (a & 1), ids[b >> 1] ^ (b & 1), -1));
        }
        for (int x : c.roots) h.outs.push_back(ids.at(x >> 1) ^ (x & 1));
        g = finish();
        cap = std::max(cap, depth_of(g));
        analyse();
    }
    static int depth_of(const Graph& x) {
        int d = 0;
        for (int o : x.outs) d = std::max(d, x.level[o >> 1]);
        return d;
    }
    int area() const { return g.size() - n - 1; }
    Circuit save() const {
        Circuit c;
        c.inputs = n;
        c.gates.resize(g.size());
        for (int k = n + 1; k < g.size(); ++k) c.gates[k] = {g.a[k], g.b[k]};
        c.roots = g.outs;
        return c;
    }
    // Walk until the step or time limit. `last` is where it stopped, the result the
    // smallest graph seen, the latest of equals.
    Circuit run() {
        Circuit least = save();
        int low = area();
        for (int i = 0; i < set.steps && area(); ++i) {
            if (Clock::now() >= end) break;
            ++tried;
            // An uphill step may use the allowance above the smallest graph; the rest never grow.
            const bool uphill = set.growth && (rng() >> 11) * 0x1p-53 < set.uphill;
            floor = uphill ? -std::max(0, low + set.growth - area()) : 0;
            int k = n + 1 + int(rng() % area());
            if (!resynthesize(k)) continue;
            if (!holds(k, best)) { ++refuted; continue; }
            Graph next = rewrite(k, best);
            if (next.size() - g.size() > -floor || depth_of(next) > cap) { release(next); continue; }
            adopt(next);
            ++taken;
            if (area() < low) { gained += low - area(); low = area(); }
            if (area() <= low) least = save();
        }
        return least;
    }
    // Test access.
    std::vector<u64> observe(int k) { const u64* c = care(k); return {c, c + words}; }
    int size() const { return g.size(); }
};
} // namespace walk
