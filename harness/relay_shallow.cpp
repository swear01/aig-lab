// Depth-oriented resynthesis of combinational AIGs over complete truth tables.
// Called by relay_shallow.py, which documents the method and passes every parameter.
#include <algorithm>
#include <chrono>
#include <climits>
#include <cmath>
#include <cstdint>
#include <cstdio>
#include <cstdlib>
#include <cstring>
#include <ctime>
#include <fstream>
#include <iostream>
#include <map>
#include <mutex>
#include <random>
#include <sstream>
#include <stdexcept>
#include <string>
#include <thread>
#include <unordered_map>
#include <vector>
using namespace std;
typedef uint64_t u64;
typedef vector<int> Ints;

static map<string, double> P;  // parameters by name
static double param(const char *name) {
    auto it = P.find(name);
    if (it == P.end()) throw runtime_error(string("missing parameter ") + name);
    return it->second;
}
static double now() { return chrono::duration<double>(chrono::steady_clock::now().time_since_epoch()).count(); }
static double process_cpu() {
    timespec t;
    clock_gettime(CLOCK_PROCESS_CPUTIME_ID, &t);
    return t.tv_sec + 1e-9 * t.tv_nsec;
}
static double wall_end, cpu_end;
static bool expired() { return now() >= wall_end || process_cpu() >= cpu_end; }

static int NI, NO;
static size_t W;       // words per truth table
static u64 LAST;       // valid bits of a word (inputs < 6)

// Structure only. Literal = 2 * node + complement; node 0 is constant false, then inputs, then gates.
struct Net {
    Ints a, b, outs;   // a, b indexed by gate
    int area() const { return a.size(); }
};

static Net read_aiger(const string &path) {
    ifstream f(path, ios::binary);
    string magic;
    int m, i, l, o, n;
    if (!(f >> magic >> m >> i >> l >> o >> n) || magic != "aig" || l || m != i + n) throw runtime_error("bad AIGER " + path);
    if (NI && (NI != i || NO != o)) throw runtime_error("mismatched dimensions " + path);
    NI = i, NO = o;
    Net g;
    g.outs.resize(o);
    for (int &x : g.outs) f >> x;
    f.get();
    auto delta = [&]() {
        int v = 0, shift = 0, c;
        do {
            if ((c = f.get()) == EOF) throw runtime_error("truncated AIGER " + path);
            v |= (c & 127) << shift, shift += 7;
        } while (c & 128);
        return v;
    };
    for (int k = 0; k < n; k++) {
        int x = 2 * (i + 1 + k) - delta(), y = x - delta();
        if (x < 0 || y < 0) throw runtime_error("bad AIGER " + path);
        g.a.push_back(x), g.b.push_back(y);
    }
    for (int x : g.outs) if (x < 0 || x > 2 * m + 1) throw runtime_error("bad AIGER " + path);
    return g;
}

static void write_aiger(const Net &g, const string &path) {
    ofstream f(path, ios::binary);
    f << "aig " << NI + g.area() << ' ' << NI << " 0 " << NO << ' ' << g.area() << '\n';
    for (int x : g.outs) f << x << '\n';
    for (int k = 0; k < g.area(); k++) {
        int hi = max(g.a[k], g.b[k]), lo = min(g.a[k], g.b[k]);
        for (int d : {2 * (NI + 1 + k) - hi, hi - lo}) {
            for (; d >= 128; d >>= 7) f.put(char((d & 127) | 128));
            f.put(char(d));
        }
    }
    if (!f.flush()) throw runtime_error("cannot write " + path);
}

// Reference-counted truth tables of one thread.
struct Tables {
    vector<u64 *> data;
    Ints refs, unused;
    int get() {
        if (unused.empty()) {
            u64 *p = (u64 *)aligned_alloc(64, max<size_t>(64, W * 8));
            if (!p) throw bad_alloc();
            data.push_back(p), refs.push_back(0), unused.push_back(data.size() - 1);
        }
        int s = unused.back();
        unused.pop_back();
        refs[s] = 1;
        return s;
    }
    void drop(int s) { if (!--refs[s]) unused.push_back(s); }
};

struct Graph {
    Ints a, b, level, slot, outs;  // indexed by node; gates start at NI + 1, topological
    vector<u64> hash;
    int size() const { return a.size(); }
    int area() const { return size() - NI - 1; }
    int depth() const {
        int d = 0;
        for (int x : outs) d = max(d, level[x >> 1]);
        return d;
    }
};

// Up to three new gates. Operands are node literals, or -1-t (complement: -4-t) for new gate t.
struct Move {
    int gates = 0, arg[3][2] = {}, root = 0, gain = 0;
    static int fresh(int t, int inv = 0) { return -1 - t - 4 * inv; }
};

struct Engine {
    Tables T;
    mt19937_64 rng;
    Graph g;
    vector<u64> spec;       // expected outputs, NO * W
    vector<u64 *> scratch;
    Ints input_slot;
    long tried = 0, taken = 0, made[4] = {};  // area steps; depth steps by kind

    double uniform() { return (rng() >> 11) * 0x1p-53; }
    int pick(int n) { return rng() % n; }
    u64 *tab(const Graph &h, int node) const { return T.data[h.slot[node]]; }

    // ---- construction -------------------------------------------------------------------
    // Builds a graph with structural and functional hashing; reuses tables of unchanged nodes.
    struct Builder {
        Engine &e;
        Graph h;
        unordered_map<u64, int> strash, byhash;
        Builder(Engine &e) : e(e) {
            strash.reserve(4096), byhash.reserve(4096);
            for (int i = 0; i <= NI; i++) {
                e.T.refs[e.input_slot[i]]++;
                push(0, 0, 0, e.input_slot[i], digest(e.T.data[e.input_slot[i]]));
            }
        }
        static u64 digest(const u64 *t) {
            u64 flip = t[0] & 1 ? LAST : 0, x = 0x9e3779b97f4a7c15ull, y = 0xc2b2ae3d27d4eb4full;
            for (size_t w = 0; w < W; w++) {
                x = (x ^ (t[w] ^ flip)) * 0xff51afd7ed558ccdull;
                x ^= x >> 32;
                y = (y << 23 | y >> 41) + x;  // rotated, so that regular differences do not cancel
            }
            return x ^ y * 0x9fb21c651e98df25ull;
        }
        int push(int a, int b, int level, int slot, u64 hash) {
            h.a.push_back(a), h.b.push_back(b), h.level.push_back(level), h.slot.push_back(slot), h.hash.push_back(hash);
            byhash.emplace(hash, h.size() - 1);
            return 2 * (h.size() - 1);
        }
        int same(const u64 *t, u64 hash, int level) {
            auto it = byhash.find(hash);
            if (it == byhash.end()) return -1;
            const u64 *o = e.tab(h, it->second);
            u64 flip = (t[0] ^ o[0]) & 1 ? LAST : 0;
            for (size_t w = 0; w < W; w++) if ((t[w] ^ flip) != o[w]) return -1;
            if (h.level[it->second] > level) { it->second = h.size(); return -1; }  // caller pushes the shallower copy
            return 2 * it->second + (flip != 0);
        }
        // old: node of e.g with this gate and an unchanged function, or -1
        int land(int x, int y, int old = -1) {
            if (x < y) swap(x, y);
            if (!y || x == (y ^ 1)) return 0;
            if (y == 1 || x == y) return x;
            u64 key = u64(x) << 32 | unsigned(y);
            auto it = strash.find(key);
            if (it != strash.end()) return it->second;
            int level = 1 + max(h.level[x >> 1], h.level[y >> 1]), slot;
            u64 hash;
            if (old >= 0) {
                slot = e.g.slot[old], hash = e.g.hash[old];
                e.T.refs[slot]++;
            } else {
                slot = e.T.get();
                u64 *t = e.T.data[slot];
                const u64 *p = e.tab(h, x >> 1), *q = e.tab(h, y >> 1);
                u64 fp = x & 1 ? LAST : 0, fq = y & 1 ? LAST : 0;
                for (size_t w = 0; w < W; w++) t[w] = (p[w] ^ fp) & (q[w] ^ fq);
                hash = digest(t);
            }
            int lit = same(e.T.data[slot], hash, level);
            if (lit >= 0) e.T.drop(slot);
            else lit = push(x, y, level, slot, hash);
            strash.emplace(key, lit);
            return lit;
        }
        void discard() { for (int s : h.slot) e.T.drop(s); }
    };

    // Copies e.g into a builder, with node `at` defined by a callback.
    struct Copy {
        Engine &e;
        Builder b;
        Ints map;
        vector<char> clean;  // the copy has the function of the original node
        int at = -1;
        const Move *move = nullptr;
        Copy(Engine &e) : e(e), b(e), map(e.g.size(), -1), clean(e.g.size(), 0) {
            for (int i = 0; i <= NI; i++) map[i] = 2 * i, clean[i] = 1;
        }
        int lit(int x) { return node(x >> 1) ^ (x & 1); }
        int node(int k) {
            if (map[k] >= 0) return map[k];
            if (k == at) return map[k] = apply(*move);
            int x = lit(e.g.a[k]), y = lit(e.g.b[k]);
            bool same = clean[e.g.a[k] >> 1] && clean[e.g.b[k] >> 1];
            int r = b.land(x, y, same ? k : -1);
            clean[k] = same || equal(k, r);
            return map[k] = r;
        }
        // Whether literal r of the copy has the function of node k. Hashes only reject.
        bool equal(int k, int r) const {
            if (b.h.hash[r >> 1] != e.g.hash[k]) return false;
            const u64 *p = e.tab(b.h, r >> 1), *q = e.tab(e.g, k), flip = r & 1 ? LAST : 0;
            for (size_t w = 0; w < W; w++) if ((p[w] ^ flip) != q[w]) return false;
            return true;
        }
        int apply(const Move &m) {
            int made[3];
            auto operand = [&](int x) {
                if (x >= 0) return lit(x);
                int t = -1 - x;
                return made[t & 3] ^ (t >> 2);
            };
            for (int i = 0; i < m.gates; i++) {
                int x = operand(m.arg[i][0]), y = operand(m.arg[i][1]);
                made[i] = b.land(x, y);
            }
            return operand(m.root);
        }
        Graph finish() {
            for (int x : e.g.outs) b.h.outs.push_back(lit(x));
            return e.compact(b.h);
        }
    };

    // Drop dangling gates. Consumes h.
    Graph compact(Graph &h) {
        int n = h.size();
        vector<char> used(n, 0);
        for (int x : h.outs) used[x >> 1] = 1;
        for (int k = n - 1; k > NI; k--) if (used[k]) used[h.a[k] >> 1] = used[h.b[k] >> 1] = 1;
        Graph r;
        Ints id(n, 0);
        for (int k = 0; k < n; k++) {
            if (k > NI && !used[k]) { T.drop(h.slot[k]); continue; }
            id[k] = r.size();
            r.a.push_back(2 * id[h.a[k] >> 1] + (h.a[k] & 1)), r.b.push_back(2 * id[h.b[k] >> 1] + (h.b[k] & 1));
            r.level.push_back(h.level[k]), r.slot.push_back(h.slot[k]), r.hash.push_back(h.hash[k]);
        }
        for (int x : h.outs) r.outs.push_back(2 * id[x >> 1] + (x & 1));
        return r;
    }

    void release(Graph &h) {
        for (int s : h.slot) T.drop(s);
        h = Graph();
    }
    void adopt(Graph &h) { release(g); g = move(h); analysed = false; }

    void load(const Net &net) {
        Builder b(*this);
        Ints map;
        for (int i = 0; i <= NI; i++) map.push_back(2 * i);
        auto lit = [&](int x) { return map[x >> 1] ^ (x & 1); };
        for (int k = 0; k < net.area(); k++) map.push_back(b.land(lit(net.a[k]), lit(net.b[k])));
        for (int x : net.outs) b.h.outs.push_back(lit(x));
        Graph h = compact(b.h);
        adopt(h);
    }
    Net save() const {
        Net net;
        net.a.assign(g.a.begin() + NI + 1, g.a.end()), net.b.assign(g.b.begin() + NI + 1, g.b.end()), net.outs = g.outs;
        return net;
    }
    bool correct() const {
        for (int o = 0; o < NO; o++) {
            const u64 *t = tab(g, g.outs[o] >> 1), *s = &spec[o * W];
            u64 flip = g.outs[o] & 1 ? LAST : 0;
            for (size_t w = 0; w < W; w++) if ((t[w] ^ flip) != s[w]) return false;
        }
        return true;
    }

    Engine(u64 seed, const Net &golden) : rng(seed) {
        for (int i = 0; i <= NI; i++) {
            int s = T.get();
            input_slot.push_back(s);
            for (size_t w = 0; w < W; w++) {
                u64 v = 0;
                if (i && i <= 6) {
                    static const u64 M[] = {0xaaaaaaaaaaaaaaaaull, 0xccccccccccccccccull, 0xf0f0f0f0f0f0f0f0ull,
                                            0xff00ff00ff00ff00ull, 0xffff0000ffff0000ull, 0xffffffff00000000ull};
                    v = M[i - 1] & LAST;
                } else if (i > 6 && w >> (i - 7) & 1) v = ~0ull;
                T.data[s][w] = v;
            }
        }
        load(golden);
        for (int x : g.outs) for (size_t w = 0; w < W; w++) spec.push_back(tab(g, x >> 1)[w] ^ (x & 1 ? LAST : 0));
    }

    // ---- analysis -----------------------------------------------------------------------
    bool analysed = false;
    int target = 0;        // required depth
    Ints required, users;
    vector<char> above;    // transitive fanout of the current node
    void analyse(int depth) {
        if (analysed && depth == target) return;
        analysed = true, target = depth;
        int n = g.size();
        required.assign(n, depth), users.assign(n, 0);
        for (int x : g.outs) users[x >> 1]++;
        for (int k = n - 1; k > NI; k--)
            for (int x : {g.a[k] >> 1, g.b[k] >> 1}) {
                required[x] = min(required[x], required[k] - 1);
                users[x]++;
            }
    }
    // Gates freed when node k is replaced and the kept nodes stay.
    int freed(int k, const int *keep, int nkeep) {
        Ints touched, stack{k};
        int n = 0;
        for (int i = 0; i < nkeep; i++) users[keep[i]] += 1 << 20;
        while (!stack.empty()) {
            int x = stack.back();
            stack.pop_back(), n++;
            for (int y : {g.a[x] >> 1, g.b[x] >> 1}) {
                touched.push_back(y);
                if (!--users[y] && y > NI) stack.push_back(y);
            }
        }
        for (int y : touched) users[y]++;
        for (int i = 0; i < nkeep; i++) users[keep[i]] -= 1 << 20;
        return n;
    }

    // Input patterns where flipping node k changes an output. Also marks its fanout cone.
    struct Word { unsigned at; u64 on, off; };
    vector<Word> care;
    void observe(int k) {
        int n = g.size();
        above.assign(n, 0);
        above[k] = 1;
        while ((int)scratch.size() < n + 1) scratch.push_back(nullptr);
        auto row = [&](int i) {
            if (!scratch[i]) scratch[i] = (u64 *)aligned_alloc(64, max<size_t>(64, W * 8));
            return scratch[i];
        };
        vector<char> changed(n, 0);
        changed[k] = 1;
        u64 *r = row(k);
        const u64 *t = tab(g, k);
        for (size_t w = 0; w < W; w++) r[w] = t[w] ^ LAST;
        for (int j = k + 1; j < n; j++) {
            int x = g.a[j], y = g.b[j];
            if (!above[x >> 1] && !above[y >> 1]) continue;
            above[j] = 1;
            if (!changed[x >> 1] && !changed[y >> 1]) continue;
            const u64 *p = changed[x >> 1] ? scratch[x >> 1] : tab(g, x >> 1);
            const u64 *q = changed[y >> 1] ? scratch[y >> 1] : tab(g, y >> 1), *o = tab(g, j);
            u64 fp = x & 1 ? LAST : 0, fq = y & 1 ? LAST : 0, diff = 0;
            r = row(j);
            for (size_t w = 0; w < W; w++) r[w] = (p[w] ^ fp) & (q[w] ^ fq), diff |= r[w] ^ o[w];
            changed[j] = diff != 0;
        }
        u64 *c = row(n);
        memset(c, 0, W * 8);
        vector<char> seen(n, 0);
        for (int x : g.outs) if (changed[x >> 1] && !seen[x >> 1]) {
            seen[x >> 1] = 1;
            const u64 *p = scratch[x >> 1], *o = tab(g, x >> 1);
            for (size_t w = 0; w < W; w++) c[w] |= p[w] ^ o[w];
        }
        care.clear();
        for (size_t w = 0; w < W; w++) if (c[w]) care.push_back({unsigned(w), c[w] & t[w], c[w] & ~t[w]});
        // A few random words first reject most divisors at once.
        for (size_t i = 0; i < min<size_t>(16, care.size()); i++) swap(care[i], care[i + pick(care.size() - i)]);
    }

    // ---- resubstitution -----------------------------------------------------------------
    struct Factor { int lit, level; };
    // up: literals that are 1 on every on-pattern. down: literals that are 0 on every off-pattern.
    void classify(const vector<Word> &words, const Ints &pool, int level, vector<Factor> &up, vector<Factor> &down) {
        up.clear(), down.clear();
        for (int d : pool) {
            if (g.level[d] > level) continue;
            const u64 *t = tab(g, d);
            u64 v0 = 0, v1 = 0, v2 = 0, v3 = 0;
            for (const Word &w : words) {
                u64 x = t[w.at];
                v0 |= w.on & ~x, v1 |= w.on & x, v2 |= w.off & x, v3 |= w.off & ~x;
                if (v0 && v1 && v2 && v3) break;
            }
            if (!v0) up.push_back({2 * d, g.level[d]});
            if (!v1) up.push_back({2 * d + 1, g.level[d]});
            if (!v2) down.push_back({2 * d, g.level[d]});
            if (!v3) down.push_back({2 * d + 1, g.level[d]});
        }
    }
    u64 word(int lit, unsigned at) const { return tab(g, lit >> 1)[at] ^ (lit & 1 ? ~0ull : 0); }

    // Pairs x, y with x & y = 0 on the off set (conjunction), or x | y = 1 on the on set.
    template <class F> void pairs(const vector<Word> &words, vector<Factor> &list, bool conjunction, F found) {
        size_t cap = param("pair_factors");
        if (list.size() > cap) {
            for (size_t i = 0; i < cap; i++) swap(list[i], list[i + pick(list.size() - i)]);
            list.resize(cap);
        }
        size_t n = list.size(), m = words.size();
        if (n < 2 || !m) return;
        vector<vector<u64>> rows(n);  // uncovered patterns of each factor
        for (size_t i = 0; i < n; i++) {
            const u64 *t = tab(g, list[i].lit >> 1);
            u64 flip = list[i].lit & 1 ? ~0ull : 0;
            rows[i].resize(m);
            for (size_t j = 0; j < m; j++) {
                u64 x = t[words[j].at] ^ flip;
                rows[i][j] = conjunction ? words[j].off & x : words[j].on & ~x;
            }
        }
        for (size_t i = 1; i < n; i++) for (size_t k = 0; k < i; k++) {
            const u64 *p = rows[i].data(), *q = rows[k].data();
            size_t j = 0;
            for (; j < m; j++) if (p[j] & q[j]) break;
            if (j == m) found(list[i], list[k]);
        }
    }

    Move best;
    int ties;
    void offer(Move m, int k, int floor) {
        int keep[6], n = 0;
        for (int i = 0; i < m.gates; i++) for (int x : m.arg[i]) if (x >= 0) keep[n++] = x >> 1;
        if (!m.gates) keep[n++] = m.root >> 1;
        m.gain = freed(k, keep, n) - m.gates;
        if (m.gain < floor) return;
        if (floor < 0 && floor > INT_MIN / 2) m.gain = 0;  // uphill step: any allowed change is as good
        if (!ties || m.gain > best.gain) best = m, ties = 1;
        else if (m.gain == best.gain && !pick(++ties)) best = m;
    }
    bool is_same(int k, int x, int y, int inv) {
        return !inv && ((x == g.a[k] && y == g.b[k]) || (x == g.b[k] && y == g.a[k]));
    }

    // Best replacement of node k no deeper than `limit`. It frees at least `floor` gates net.
    bool resub(int k, int limit, int floor) {
        ties = 0;
        observe(k);
        u64 on = 0, off = 0;
        for (const Word &w : care) on |= w.on, off |= w.off;
        if (!on || !off) { best = Move(), best.root = on ? 1 : 0, best.gain = 1, ties = 1; return true; }
        if (limit < 0) return false;
        Ints pool;
        for (int d = 1; d < g.size(); d++) if (!above[d] && g.level[d] <= limit) pool.push_back(d);
        size_t cap = param("divisors");
        if (pool.size() > cap) {
            for (size_t i = 0; i < cap; i++) swap(pool[i], pool[i + pick(pool.size() - i)]);
            pool.resize(cap);
        }
        vector<Factor> up, down, u2, d2;
        classify(care, pool, limit, up, down);
        for (const Factor &f : up) for (const Factor &h : down) if (f.lit == h.lit) {
            Move m;
            m.root = f.lit;
            offer(m, k, floor);
        }
        if (ties || limit < 1) return ties;
        auto shallow = [](vector<Factor> &v, int level) {
            v.erase(remove_if(v.begin(), v.end(), [&](const Factor &f) { return f.level > level; }), v.end());
        };
        shallow(up, limit - 1), shallow(down, limit - 1);
        vector<Factor> pu = up, pd = down;
        pairs(care, pu, true, [&](const Factor &x, const Factor &y) {
            if (is_same(k, x.lit, y.lit, 0)) return;
            Move m;
            m.gates = 1, m.arg[0][0] = x.lit, m.arg[0][1] = y.lit, m.root = Move::fresh(0);
            offer(m, k, floor);
        });
        pairs(care, pd, false, [&](const Factor &x, const Factor &y) {
            Move m;
            m.gates = 1, m.arg[0][0] = x.lit ^ 1, m.arg[0][1] = y.lit ^ 1, m.root = Move::fresh(0, 1);
            offer(m, k, floor);
        });
        if (limit < 2) return ties;
        int room = freed(k, nullptr, 0);
        if (room - 2 >= floor) {
            // outer & (x | y), outer & x & y and their duals: fix outer, then solve the rest.
            int outer = param("outer_factors");
            for (int side = 0; side < 2; side++) {
                vector<Factor> &list = side ? down : up;
                for (int t = 0; t < outer && t < (int)list.size(); t++) {
                    swap(list[t], list[t + pick(list.size() - t)]);
                    int p = list[t].lit;
                    vector<Word> rest;
                    bool useful = false;
                    for (Word w : care) {
                        u64 x = word(p, w.at);
                        if (side) useful |= (w.on & x) != 0, w.on &= ~x;
                        else useful |= (w.off & ~x) != 0, w.off &= x;
                        if (w.on | w.off) rest.push_back(w);
                    }
                    if (!useful) continue;
                    classify(rest, pool, limit - 2, u2, d2);
                    for (int inner = 0; inner < 2; inner++)
                        pairs(rest, inner ? d2 : u2, !inner, [&](const Factor &x, const Factor &y) {
                            Move m;
                            m.gates = 2;
                            m.arg[0][0] = x.lit ^ inner, m.arg[0][1] = y.lit ^ inner;
                            m.arg[1][0] = p ^ side, m.arg[1][1] = Move::fresh(0, inner ^ side);
                            m.root = Move::fresh(1, side);
                            offer(m, k, floor);
                        });
                }
            }
        }
        if (room - 3 >= floor) exclusive(k, limit, pool, floor), selected(k, limit, floor, u2, d2);
        return ties;
    }

    // x ^ y, by matching 64 sampled care patterns and then checking all of them.
    void exclusive(int k, int limit, const Ints &pool, int floor) {
        struct Sample { unsigned at; int bit; };
        vector<Sample> sample;
        u64 key = 0;
        for (int i = 0; i < 64; i++) {
            const Word &w = care[pick(care.size())];
            u64 c = w.on | w.off;
            for (int skip = pick(__builtin_popcountll(c)); skip; skip--) c &= c - 1;
            int bit = __builtin_ctzll(c);
            key |= (w.on >> bit & 1) << i;
            sample.push_back({w.at, bit});
        }
        unordered_map<u64, int> seen;
        int checks = param("xor_checks");
        for (int d : pool) {
            if (g.level[d] > limit - 2) continue;
            const u64 *t = tab(g, d);
            u64 v = 0;
            for (int i = 0; i < 64; i++) v |= (t[sample[i].at] >> sample[i].bit & 1) << i;
            for (int inv = 0; inv < 2 && checks > 0; inv++) {
                auto it = seen.find(v ^ key ^ (inv ? ~0ull : 0));
                if (it == seen.end()) continue;
                checks--;
                const u64 *o = tab(g, it->second);
                bool ok = true;
                for (const Word &w : care) {
                    u64 x = t[w.at] ^ o[w.at] ^ (inv ? ~0ull : 0);
                    if ((w.on & ~x) | (w.off & x)) { ok = false; break; }
                }
                if (!ok) continue;
                int x = 2 * d, y = 2 * it->second + inv;
                Move m;
                m.gates = 3;
                m.arg[0][0] = x, m.arg[0][1] = y, m.arg[1][0] = x ^ 1, m.arg[1][1] = y ^ 1;
                m.arg[2][0] = Move::fresh(0, 1), m.arg[2][1] = Move::fresh(1, 1);
                m.root = Move::fresh(2);
                offer(m, k, floor);
            }
            seen.emplace(v, d);
        }
    }

    // s ? x : y for a few selectors s.
    void selected(int k, int limit, int floor, vector<Factor> &u2, vector<Factor> &d2) {
        Ints pool;
        for (int d = 1; d < g.size(); d++) if (!above[d] && g.level[d] <= limit - 2) pool.push_back(d);
        if (pool.empty()) return;
        for (int t = param("selectors"); t > 0; t--) {
            int s = pool[pick(pool.size())], data[2] = {-1, -1};
            for (int half = 0; half < 2; half++) {
                vector<Word> rest;
                u64 on = 0, off = 0;
                for (Word w : care) {
                    u64 x = word(2 * s + half, w.at);
                    w.on &= x, w.off &= x, on |= w.on, off |= w.off;
                    if (w.on | w.off) rest.push_back(w);
                }
                if (!on || !off) break;  // covered by the two-gate forms
                classify(rest, pool, limit - 2, u2, d2);
                size_t j = 0;
                int n = 0;
                for (const Factor &f : u2) {
                    // Both lists are sorted by node, like the pool.
                    while (j < d2.size() && (d2[j].lit >> 1) < (f.lit >> 1)) j++;
                    for (size_t i = j; i < d2.size() && (d2[i].lit >> 1) == (f.lit >> 1); i++)
                        if (d2[i].lit == f.lit && !pick(++n)) data[half] = f.lit;
                }
                if (data[half] < 0) break;
            }
            if (data[0] < 0 || data[1] < 0) continue;
            Move m;
            m.gates = 3;
            m.arg[0][0] = 2 * s, m.arg[0][1] = data[0] ^ 1, m.arg[1][0] = 2 * s + 1, m.arg[1][1] = data[1] ^ 1;
            m.arg[2][0] = Move::fresh(0, 1), m.arg[2][1] = Move::fresh(1, 1);
            m.root = Move::fresh(2);
            offer(m, k, floor);
        }
    }

    Graph rewrite(int k, const Move &m) {
        Copy c(*this);
        c.at = k, c.move = &m;
        return c.finish();
    }

    // ---- depth moves --------------------------------------------------------------------
    // Rebuild the conjunction at k from its leaves by arrival, opening critical shared gates.
    bool balance(int k, Graph &out) {
        Ints leaves{2 * k};
        int cap = param("balance_leaves");
        for (bool open = true; open && (int)leaves.size() < cap;) {
            open = false;
            sort(leaves.begin(), leaves.end(), [&](int x, int y) { return g.level[x >> 1] > g.level[y >> 1]; });
            for (size_t i = 0; i < leaves.size(); i++) {
                int x = leaves[i];
                if (x & 1 || (x >> 1) <= NI) continue;
                if (x != 2 * k && users[x >> 1] > 1 && g.level[x >> 1] < g.level[leaves[0] >> 1]) continue;
                leaves[i] = g.a[x >> 1], leaves.push_back(g.b[x >> 1]);
                open = true;
                break;
            }
        }
        sort(leaves.begin(), leaves.end());
        leaves.erase(unique(leaves.begin(), leaves.end()), leaves.end());
        Ints levels;
        for (int x : leaves) levels.push_back(g.level[x >> 1]);
        if (tree_level(levels) >= g.level[k]) return false;
        Copy c(*this);
        Ints made;
        for (int x : leaves) made.push_back(c.lit(x));
        shuffle(made.begin(), made.end(), rng);
        return settle(c, k, tree(c.b, made), out);
    }
    bool settle(Copy &c, int k, int lit, Graph &out) {
        if (c.b.h.level[lit >> 1] >= g.level[k]) { c.b.discard(); return false; }
        // Don't cares may have changed the function of k.
        c.map[k] = lit, c.clean[k] = c.equal(k, lit);
        out = c.finish();
        return true;
    }

    // k = x ? k[x=1] : k[x=0] for a late signal x on a critical path into k.
    bool expand(int k, Graph &out) {
        int x = k, steps = 3 + pick(max(1, int(param("expand_levels")) - 2));
        for (; steps && x > NI; steps--) {
            int p = g.a[x] >> 1, q = g.b[x] >> 1;
            if (g.level[p] < g.level[q] || (g.level[p] == g.level[q] && pick(2))) swap(p, q);
            x = p;
        }
        if (!x || g.level[k] - g.level[x] < 3) return false;
        vector<char> cone(g.size(), 0);
        cone[x] = 1;
        for (int j = x + 1; j <= k; j++) cone[j] = cone[g.a[j] >> 1] || cone[g.b[j] >> 1];
        Copy c(*this);
        int value[2];
        for (int v = 0; v < 2; v++) {
            unordered_map<int, int> made{{x, v}};
            auto build = [&](auto &self, int node) -> int {
                auto it = made.find(node);
                if (it != made.end()) return it->second;
                if (!cone[node]) return c.node(node);
                int p = self(self, g.a[node] >> 1) ^ (g.a[node] & 1), q = self(self, g.b[node] >> 1) ^ (g.b[node] & 1);
                return made[node] = c.b.land(p, q);
            };
            value[v] = build(build, k);
        }
        int s = c.node(x), lo = value[0], hi = value[1];
        Builder &b = c.b;
        // Skip a product when one cofactor implies the other.
        auto implies = [&](int p, int q) {
            const u64 *s = tab(b.h, p >> 1), *t = tab(b.h, q >> 1);
            u64 fp = p & 1 ? LAST : 0, fq = q & 1 ? LAST : 0;
            for (size_t w = 0; w < W; w++) if ((s[w] ^ fp) & ~(t[w] ^ fq) & LAST) return false;
            return true;
        };
        int r;
        if (implies(lo, hi)) r = b.land(b.land(s, hi) ^ 1, lo ^ 1) ^ 1;
        else if (implies(hi, lo)) r = b.land(b.land(s ^ 1, lo) ^ 1, hi ^ 1) ^ 1;
        else r = b.land(b.land(s, hi) ^ 1, b.land(s ^ 1, lo) ^ 1) ^ 1;
        return settle(c, k, r, out);
    }

    // Irredundant cover of a function between `on` and `upper` over variables below n (Minato-Morreale).
    // Gives up once there are more than `limit` cubes; the result is then meaningless.
    struct Cube { unsigned pos, neg; };
    static vector<u64> cover(const vector<u64> &on, const vector<u64> &upper, int n, vector<Cube> &cubes, size_t limit) {
        size_t m = on.size();
        bool none = true, all = true;
        for (size_t i = 0; i < m; i++) none &= !on[i], all &= !~upper[i];
        if (none || cubes.size() > limit) return vector<u64>(m, 0);
        if (all) { cubes.push_back({0, 0}); return vector<u64>(m, ~0ull); }
        int v = n - 1;
        static const u64 M[] = {0xaaaaaaaaaaaaaaaaull, 0xccccccccccccccccull, 0xf0f0f0f0f0f0f0f0ull,
                                0xff00ff00ff00ff00ull, 0xffff0000ffff0000ull, 0xffffffff00000000ull};
        auto half = [&](const vector<u64> &t, int side) {
            if (v >= 6) return vector<u64>(t.begin() + side * m / 2, t.begin() + (side + 1) * m / 2);
            int s = 1 << v;
            u64 x = side ? t[0] & M[v] : t[0] & ~M[v];
            return vector<u64>{side ? x | x >> s : x | x << s};
        };
        vector<u64> on0 = half(on, 0), on1 = half(on, 1), up0 = half(upper, 0), up1 = half(upper, 1);
        size_t h = on0.size(), first = cubes.size();
        vector<u64> x(h), y(h), z(h), up(h);
        for (size_t i = 0; i < h; i++) x[i] = on0[i] & ~up1[i], y[i] = on1[i] & ~up0[i];
        vector<u64> c0 = cover(x, up0, v, cubes, limit);
        size_t second = cubes.size();
        vector<u64> c1 = cover(y, up1, v, cubes, limit);
        size_t third = cubes.size();
        for (size_t i = first; i < second; i++) cubes[i].neg |= 1u << v;
        for (size_t i = second; i < third; i++) cubes[i].pos |= 1u << v;
        for (size_t i = 0; i < h; i++) z[i] = (on0[i] & ~c0[i]) | (on1[i] & ~c1[i]), up[i] = up0[i] & up1[i];
        vector<u64> c2 = cover(z, up, v, cubes, limit), r(m);
        if (v >= 6) for (size_t i = 0; i < h; i++) r[i] = c0[i] | c2[i], r[h + i] = c1[i] | c2[i];
        else r[0] = ((c0[0] | c2[0]) & ~M[v]) | ((c1[0] | c2[0]) & M[v]);
        return r;
    }

    // Conjunction of literals, joining the earliest two first.
    static int tree(Builder &b, Ints made) {
        if (made.empty()) return 1;
        while (made.size() > 1) {
            stable_sort(made.begin(), made.end(), [&](int x, int y) { return b.h.level[x >> 1] > b.h.level[y >> 1]; });
            int x = made.back();
            made.pop_back();
            made.back() = b.land(x, made.back());
        }
        return made[0];
    }

    static int tree_level(Ints levels) {
        if (levels.empty()) return 0;
        sort(levels.rbegin(), levels.rend());
        while (levels.size() > 1) {
            int x = levels[levels.size() - 2] + 1;  // the later of the earliest two, plus one gate
            levels.resize(levels.size() - 2);
            levels.insert(upper_bound(levels.begin(), levels.end(), x, greater<int>()), x);
        }
        return levels[0];
    }

    // Rebuild k as an arrival-balanced sum of products over a cut, using observability and
    // unreachable cut patterns as don't cares. Needs the care set left by resub(k).
    bool collapse(int k, Graph &out) {
        Ints cut{k};
        int size = 3 + pick(max(1, int(param("cut_leaves")) - 2));
        vector<char> seen(g.size(), 0);
        while (true) {
            int at = -1;
            for (size_t i = 0; i < cut.size(); i++)
                if (cut[i] > NI && (at < 0 || g.level[cut[i]] > g.level[cut[at]])) at = i;
            if (at < 0) break;
            Ints next;
            for (int c : {g.a[cut[at]] >> 1, g.b[cut[at]] >> 1}) if (!seen[c]) seen[c] = 1, next.push_back(c);
            if ((int)(cut.size() - 1 + next.size()) > size) break;
            cut.erase(cut.begin() + at);
            cut.insert(cut.end(), next.begin(), next.end());
        }
        int n = cut.size();
        if (n < 3) return false;
        // Early signals become the top variables, so they are split first.
        sort(cut.begin(), cut.end(), [&](int x, int y) { return g.level[x] > g.level[y]; });
        size_t m = n > 6 ? size_t(1) << (n - 6) : 1;
        vector<u64> on(m, 0), off(m, 0);
        for (const Word &w : care) {
            u64 value[16];
            for (int i = 0; i < n; i++) value[i] = tab(g, cut[i])[w.at];
            for (u64 c = w.on | w.off; c; c &= c - 1) {
                int bit = __builtin_ctzll(c);
                unsigned p = 0;
                for (int i = 0; i < n; i++) p |= (value[i] >> bit & 1) << i;
                ((w.on >> bit & 1) ? on : off)[p >> 6] |= 1ull << (p & 63);
            }
        }
        if (n < 6) for (int s = 1 << n; s < 64; s *= 2) on[0] |= on[0] << s, off[0] |= off[0] << s;
        // Estimate the depth of both phases and build only the shallower one, if it helps.
        vector<Cube> chosen;
        int least = g.level[k], inverted = 0;
        for (int phase = 0; phase < 2; phase++) {
            vector<u64> upper(m);
            for (size_t i = 0; i < m; i++) upper[i] = phase ? ~on[i] : ~off[i];
            vector<Cube> cubes;
            size_t limit = param("cubes");
            cover(phase ? off : on, upper, n, cubes, limit);
            if (cubes.size() > limit) continue;
            Ints sum;
            for (const Cube &q : cubes) {
                Ints product;
                for (int i = 0; i < n; i++) if ((q.pos | q.neg) >> i & 1) product.push_back(g.level[cut[i]]);
                sum.push_back(tree_level(product));
            }
            int level = tree_level(sum);
            if (level < least || (chosen.size() && level == least && cubes.size() < chosen.size()))
                least = level, inverted = phase, chosen = cubes;
        }
        if (chosen.empty()) return false;
        Copy c(*this);
        Ints sum;
        for (const Cube &q : chosen) {
            Ints product;
            for (int i = 0; i < n; i++) if ((q.pos | q.neg) >> i & 1) product.push_back(c.node(cut[i]) ^ (q.neg >> i & 1));
            sum.push_back(tree(c.b, product) ^ 1);
        }
        int lit = tree(c.b, sum) ^ 1 ^ inverted;
        return settle(c, k, lit, out);
    }

    // One step towards depth `goal`: try several critical nodes and keep the cheapest reduction.
    bool deepen_less(int goal, double exchange) {
        analyse(goal);
        Ints nodes;
        for (int k = NI + 1; k < g.size(); k++) if (g.level[k] > max(1, required[k])) nodes.push_back(k);
        if (nodes.empty()) return false;
        int before = nodes.size(), area = g.area();
        Graph chosen;
        int chosen_kind = 0;
        double value = 1e18;
        shuffle(nodes.begin(), nodes.end(), rng);
        int samples = param("critical_samples");
        for (int k : nodes) {
            if (samples <= 0 || expired()) break;
            Graph trial[4];
            int n = 0, kind[4];
            if (balance(k, trial[n])) kind[n++] = 0;
            if (expand(k, trial[n])) kind[n++] = 1;
            if (resub(k, g.level[k] - 1, INT_MIN / 2)) trial[n] = rewrite(k, best), kind[n++] = 2;
            if (collapse(k, trial[n])) kind[n++] = 3;
            samples -= n > 0;
            for (int i = 0; i < n; i++) {
                double cost = trial[i].area() - area + exchange * (violations(trial[i], goal) - before) + 1e-3 * uniform();
                if (cost < value) value = cost, chosen_kind = kind[i], swap(chosen, trial[i]);
                release(trial[i]);
            }
        }
        if (!chosen.size()) return false;
        made[chosen_kind]++;
        adopt(chosen);
        return true;
    }
    static int violations(const Graph &h, int goal) {
        Ints need(h.size(), goal);
        int n = 0;
        for (int k = h.size() - 1; k > NI; k--) {
            for (int x : {h.a[k] >> 1, h.b[k] >> 1}) need[x] = min(need[x], need[k] - 1);
            n += h.level[k] > max(1, need[k]);
        }
        return n;
    }

    // One area step within the required depth. Equal-size changes are kept to move on.
    bool shrink(int depth, int slack) {
        if (!g.area()) return false;
        analyse(depth);
        int k = NI + 1 + pick(g.area());
        tried++;
        if (!resub(k, max(required[k], g.level[k]), -slack)) return false;
        Graph h = rewrite(k, best);
        if (h.area() > g.area() + slack || h.depth() > max(depth, g.depth())) { release(h); return false; }
        adopt(h);
        taken++;
        return true;
    }
};

// ---- shared front ---------------------------------------------------------------------------
static mutex lock_front;
static map<int, Net> front;        // depth -> smallest circuit found at exactly that depth
static map<int, double> spent;
static vector<pair<int, Net>> starts;

static bool record(Engine &e) {
    int depth = e.g.depth(), area = e.g.area();
    lock_guard<mutex> guard(lock_front);
    for (auto &[d, net] : front) if (d <= depth && net.area() <= area) return false;
    if (!e.correct()) throw runtime_error("rewriting changed the function");
    front[depth] = e.save();
    for (auto it = front.upper_bound(depth); it != front.end();)
        it = it->second.area() >= area ? front.erase(it) : next(it);
    return true;
}

// Smallest known area at depth <= d, or that of the shallowest circuit.
static int area_near(int d) {
    lock_guard<mutex> guard(lock_front);
    auto it = front.upper_bound(d);
    if (it != front.begin()) --it;
    return it->second.area();
}

static void work(int index, const Net &golden, int limit) {
    Engine e(u64(param("seed")) * 1000003 + index, golden);
    double grow = param("growth"), late = param("start_probability");
    while (!expired()) {
        // Choose a depth by time served against its 1/d weight, down to one below the front.
        int goal, from;
        Net net;
        {
            lock_guard<mutex> guard(lock_front);
            if (!front.begin()->second.area()) break;  // wires only
            int least = front.begin()->first, most = min(limit, prev(front.end())->first);
            goal = max(1, least - 1);
            double best = 1e18;
            for (int d = goal; d <= max(goal, most); d++) {
                double t = spent[d] * pow(d, param("depth_bias")) * (1 + 0.1 * e.uniform());
                if (t < best) best = t, goal = d;
            }
            // Start from this depth, or push down a circuit that is up to `reach` levels deeper.
            int reach = e.pick(int(param("reach")) + 1);
            auto it = front.upper_bound(goal + reach);
            if (it != front.begin()) --it;
            net = it->second, from = it->first;
            if (e.uniform() < param("dive_probability")) goal = 1;
            if (e.uniform() < late) tie(from, net) = starts[e.pick(starts.size())];
        }
        double began = now();
        e.load(net);
        int dry = 0;
        double exchange = param("exchange_low") * pow(param("exchange_high") / param("exchange_low"), e.uniform());
        int served = goal, aim = e.g.depth();
        bool ok = true;
        while (e.g.depth() > goal && !expired()) {
            int depth = e.g.depth();
            if (depth <= aim) aim = depth - 1 - int(param("stride") * depth * e.uniform());
            if (!e.deepen_less(max(goal, aim), exchange) || e.g.area() > grow * max(1, area_near(depth - 1))) { ok = false; break; }
            for (int i = param("cleanup"); i > 0; i--) e.shrink(max(goal, aim), 0);
            if (e.g.depth() < depth) record(e);
        }
        if (ok) {
            int patience = param("patience"), low = e.g.area();
            while (dry < patience && !expired()) {
                int slack = e.uniform() < param("uphill_probability") ? e.pick(int(param("uphill")) + 1) : 0;
                if (e.g.area() + slack > low + param("uphill")) slack = 0;
                e.shrink(goal, slack);
                if (e.g.area() < low) low = e.g.area(), dry = 0, record(e);
                else dry++;
            }
            record(e);
        }
        lock_guard<mutex> guard(lock_front);
        spent[served] += now() - began;
    }
    lock_guard<mutex> guard(lock_front);
    cerr << "worker " << index << " tried " << e.tried << " taken " << e.taken << " balance " << e.made[0]
         << " expand " << e.made[1] << " resub " << e.made[2] << " collapse " << e.made[3] << '\n';
}

int main(int argc, char **argv) try {
    // relay_shallow OUT_DIR name=value ... -- START.aig ...
    int i = 2;
    for (; i < argc && string(argv[i]) != "--"; i++) {
        string s = argv[i];
        size_t at = s.find('=');
        P[s.substr(0, at)] = stod(s.substr(at + 1));
    }
    wall_end = now() + param("wall"), cpu_end = param("cpu");
    vector<Net> nets;
    for (i++; i < argc; i++) nets.push_back(read_aiger(argv[i]));
    if (nets.empty()) throw runtime_error("no starting circuit");
    if (NI > 20) throw runtime_error("too many inputs");
    W = NI > 6 ? size_t(1) << (NI - 6) : 1, LAST = NI < 6 ? (1ull << (1 << NI)) - 1 : ~0ull;
    {
        Engine e(0, nets[0]);
        for (const Net &net : nets) {
            e.load(net);
            if (!e.correct()) throw runtime_error("starting circuits differ in function");
            starts.push_back({e.g.depth(), e.save()});
            record(e);
        }
    }
    vector<thread> pool;
    for (int t = 0; t < param("threads"); t++) pool.emplace_back(work, t, cref(nets[0]), int(param("depth")));
    for (thread &t : pool) t.join();
    for (auto &[depth, net] : front) {
        string name = to_string(depth) + ".aig";
        write_aiger(net, string(argv[1]) + "/" + name);
        cout << depth << ' ' << net.area() << ' ' << name << '\n';
    }
    return 0;
} catch (const exception &e) {
    cerr << e.what() << '\n';
    return 1;
}
