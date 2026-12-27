// Circuits for a table: Shannon splits that reuse every signal built so far on the rows that matter.
//
//   table_synth < REQUEST > CIRCUITS        used by harness/table_synth.py, which describes both
//
// A function is wanted as (on, off): its value is free on every other row. In order of cost it becomes a
// known signal, one or two gates on known signals, or an XOR of two. Otherwise it is split: on one input
// into a multiplexer, or on up to five into an OR of decoded terms, which is shallower. Each half is free
// where the split does not lead, so it often matches a known signal. The level limit decides which split is
// allowed. No clock, no hash order and no random seed enters, so equal requests give equal circuits.
#include <algorithm>
#include <cstdint>
#include <cstdio>
#include <map>
#include <numeric>
#include <set>
#include <unordered_map>
#include <vector>
using namespace std;
typedef uint64_t u64;
typedef vector<u64> Table;

static const u64 PATTERN[6] = {0xAAAAAAAAAAAAAAAAull, 0xCCCCCCCCCCCCCCCCull, 0xF0F0F0F0F0F0F0F0ull,
                               0xFF00FF00FF00FF00ull, 0xFFFF0000FFFF0000ull, 0xFFFFFFFF00000000ull};
static int n, m, words;
static vector<int> arrival;
static struct { int slacks, tries, tops; long nodes, work, total; } cfg;

struct Rng {
    u64 s;
    u64 next() {
        u64 z = s += 0x9E3779B97F4A7C15ull;
        z = (z ^ z >> 30) * 0xBF58476D1CE4E5B9ull;
        z = (z ^ z >> 27) * 0x94D049BB133111EBull;
        return z ^ z >> 31;
    }
    int below(int k) { return next() % k; }
};
static inline u64 input(int v, int w) { return v < 6 ? PATTERN[v] : (w >> (v - 6) & 1) ? ~0ull : 0; }
static bool zero(const Table &a) { for (u64 x : a) if (x) return false; return true; }
static int log2up(int k) { int r = 0; while (1 << r < k) r++; return r; }

struct Stop {};
struct Want { vector<int> at; vector<u64> on, off; };  // only the words with rows that matter
struct Cand { int lit, cover; };

static Want compact(const Table &on, const Table &off) {
    Want s;
    for (int i = 0; i < words; i++) if (on[i] | off[i]) { s.at.push_back(i); s.on.push_back(on[i]); s.off.push_back(off[i]); }
    return s;
}

static map<vector<int>, int> needed;
// Levels that surely suffice for any function of inputs with these arrivals, latest first.
static int need(const vector<int> &a) {
    if (a.empty()) return 0;
    if (a.size() == 1) return a[0];
    auto it = needed.find(a);
    if (it != needed.end()) return it->second;
    int best = 1 << 20;
    for (int k = 1; k <= 5 && k <= (int)a.size(); k++)
        best = min(best, k + 1 + max(need(vector<int>(a.begin() + k, a.end())), a[0] + log2up(k)));
    return needed[a] = best;
}
static int need_of(vector<int> vars) {
    for (int &v : vars) v = arrival[v];
    sort(vars.rbegin(), vars.rend());
    return need(vars);
}

struct Synth {
    vector<Table> node; vector<int> lev; vector<pair<int, int>> gate; map<pair<int, int>, int> known;
    vector<int> order; long limit, most, work = 0; int asked[2][24] = {}, hit[2][24] = {};

    Synth(const vector<int> &order, long limit, long most) : order(order), limit(limit), most(most) {
        node.push_back(Table(words, 0)); lev.push_back(0); gate.push_back({0, 0});
        for (int i = 0; i < n; i++) {
            Table t(words); for (int w = 0; w < words; w++) t[w] = input(i, w);
            node.push_back(t); lev.push_back(arrival[i]); gate.push_back({0, 0});
        }
    }
    int level(int l) const { return lev[l >> 1]; }
    int land(int a, int b) {
        if (a > b) swap(a, b);
        if (a == 0 || a == (b ^ 1)) return 0;
        if (a == 1 || a == b) return b;
        auto key = make_pair(a, b);
        auto it = known.find(key);
        if (it != known.end()) return it->second;
        Table t(words); const Table &x = node[a >> 1], &y = node[b >> 1]; u64 f = -(u64)(a & 1), g = -(u64)(b & 1);
        for (int i = 0; i < words; i++) t[i] = (x[i] ^ f) & (y[i] ^ g);
        node.push_back(move(t)); lev.push_back(1 + max(level(a), level(b))); gate.push_back(key);
        if ((long)node.size() > limit) throw Stop();
        return known[key] = 2 * (int)(node.size() - 1);
    }
    int lor(int a, int b) { return land(a ^ 1, b ^ 1) ^ 1; }
    int lxor(int a, int b) { return lor(land(a, b ^ 1), land(a ^ 1, b)); }
    int mux(int s, int t, int e) {
        if (t == e) return t;
        if (t == (e ^ 1)) return lxor(s, e);
        return lor(land(s, t), land(s ^ 1, e));
    }
    void spend(long k) { work += k; if (work > most) throw Stop(); }

    // The earliest known literal with the wanted values, or -1.
    int scan(const Want &s, int L) {
        int K = s.at.size(), best = -1; long ops = 0;
        if (!K) return 0;
        for (int v = 0; v < (int)node.size(); v++) {
            if (lev[v] > L) continue;
            const u64 *t = node[v].data(); bool p = true, q = true; int i = 0;
            for (; (p || q) && i < K; i++) {
                u64 w = t[s.at[i]];
                if ((s.on[i] & ~w) | (s.off[i] & w)) p = false;
                if ((s.on[i] & w) | (s.off[i] & ~w)) q = false;
            }
            ops += i;
            if ((p || q) && (best < 0 || lev[v] < level(best))) best = 2 * v + !p;
        }
        spend(ops);
        return best;
    }
    // Literals that are 1 on all of on (of off with flip), most zeros in the other set first.
    vector<Cand> supersets(const Want &s, int L, bool flip) {
        const auto &keep = flip ? s.off : s.on, &drop = flip ? s.on : s.off; int K = s.at.size(); long ops = 0; vector<Cand> out;
        for (int v = 0; v < (int)node.size(); v++) {
            if (lev[v] > L) continue;
            const u64 *t = node[v].data();
            for (int c = 0; c < 2; c++) {
                u64 f = -(u64)c; int i = 0, cover = 0;
                while (i < K && !(keep[i] & ~(t[s.at[i]] ^ f))) i++;
                ops += i + 1;
                if (i < K) continue;
                for (i = 0; i < K; i++) cover += __builtin_popcountll(drop[i] & ~(t[s.at[i]] ^ f));
                ops += K;
                if (cover) out.push_back({2 * v + c, cover});
            }
        }
        spend(ops);
        stable_sort(out.begin(), out.end(), [](const Cand &a, const Cand &b) { return a.cover > b.cover; });
        return out;
    }
    // Two of these literals whose AND has the wanted values.
    bool both(const Want &s, const vector<Cand> &c, bool flip, int &a, int &b) {
        const auto &drop = flip ? s.on : s.off; int K = s.at.size(), total = 0; long ops = 0; vector<u64> rest(K);
        for (u64 x : drop) total += __builtin_popcountll(x);
        for (size_t i = 0; i < c.size() && i < 400 && 2 * c[i].cover >= total; i++) {
            const u64 *t = node[c[i].lit >> 1].data(); u64 f = -(u64)(c[i].lit & 1);
            for (int k = 0; k < K; k++) rest[k] = drop[k] & (t[s.at[k]] ^ f);
            ops += K;
            for (size_t j = i + 1; j < c.size() && c[i].cover + c[j].cover >= total; j++) {
                const u64 *u = node[c[j].lit >> 1].data(); u64 g = -(u64)(c[j].lit & 1); int k = 0;
                while (k < K && !(rest[k] & (u[s.at[k]] ^ g))) k++;
                ops += k + 1;
                if (k == K) { a = c[i].lit; b = c[j].lit; spend(ops); return true; }
            }
        }
        spend(ops);
        return false;
    }
    bool unequal(const Want &s, int L, int &a, int &b) {  // a XOR b
        int K = s.at.size(); Rng rng{1}; vector<pair<int, int>> rows; u64 goal = 0;
        for (int i = 0; rows.size() < 64 && i < 2000; i++) {
            int k = rng.below(K), j = rng.below(64);
            if ((s.on[k] | s.off[k]) >> j & 1) { goal |= (s.on[k] >> j & 1) << rows.size(); rows.push_back({s.at[k], j}); }
        }
        if (rows.size() < 64) return false;
        spend(node.size() * 16);
        unordered_map<u64, vector<int>> seen; seen.reserve(2 * node.size());
        for (int v = 1; v < (int)node.size(); v++) {
            if (lev[v] > L) continue;
            const u64 *t = node[v].data(); u64 key = 0;
            for (int i = 0; i < 64; i++) key |= (t[rows[i].first] >> rows[i].second & 1) << i;
            for (int c = 0; c < 2; c++) {
                auto it = seen.find(key ^ goal ^ -(u64)c);
                if (it == seen.end()) continue;
                for (int u : it->second) {
                    const u64 *x = node[u].data(); int i = 0;
                    for (; i < K; i++) { u64 y = t[s.at[i]] ^ x[s.at[i]] ^ -(u64)c; if ((s.on[i] & ~y) | (s.off[i] & y)) break; }
                    spend(i + 1);
                    if (i == K) { a = 2 * v + c; b = 2 * u; return true; }
                }
            }
            auto &same = seen[key];
            if (same.size() < 8) same.push_back(v);
        }
        return false;
    }
    // Skip a costly test on sizes where it keeps failing, apart from one call in eight.
    bool worth(int test, int size) { int t = asked[test][size]++; return t < 40 || hit[test][size] * 100 >= t || t % 8 == 0; }

    int few(const Want &s, int L) {
        int l = scan(s, L), a, b, rows = 0;
        if (l >= 0) return l;
        for (size_t i = 0; i < s.at.size(); i++) rows += __builtin_popcountll(s.on[i] | s.off[i]);
        int size = min(23, log2up(rows)); vector<Cand> c[2];
        for (int f = 0; f < 2; f++) { c[f] = supersets(s, L - 1, f); if (both(s, c[f], f, a, b)) return land(a, b) ^ f; }
        if (worth(0, size)) for (int f = 0; f < 2; f++) for (int i = 0; i < (int)c[f].size() && i < cfg.tops; i++) {
            // a & (b | c): the rows where a is 0 become free
            Want r; const u64 *t = node[c[f][i].lit >> 1].data(); u64 g = -(u64)(c[f][i].lit & 1);
            const auto &on = f ? s.off : s.on, &off = f ? s.on : s.off;
            for (size_t k = 0; k < s.at.size(); k++) {
                u64 o = off[k] & (t[s.at[k]] ^ g);
                if (on[k] | o) { r.at.push_back(s.at[k]); r.on.push_back(on[k]); r.off.push_back(o); }
            }
            if (both(r, supersets(r, L - 2, true), true, a, b)) { hit[0][size]++; return land(c[f][i].lit, land(a, b) ^ 1) ^ f; }
        }
        if (worth(1, size) && unequal(s, L - 2, a, b)) { hit[1][size]++; return lxor(a, b); }
        return -1;
    }
    static bool depends(const Table &on, const Table &off, int v) {
        if (v < 6) {
            for (int w = 0; w < words; w++)
                if ((((on[w] & PATTERN[v]) >> (1 << v)) & off[w]) | (((off[w] & PATTERN[v]) >> (1 << v)) & on[w])) return true;
        } else for (int w = 0, d = 1 << (v - 6); w < words; w++)
            if (!(w & d) && ((on[w | d] & off[w]) | (off[w | d] & on[w]))) return true;
        return false;
    }
    // Inputs that decide the wanted values together, in this order. An input that alone makes no difference
    // is dropped only after its two halves are joined: two such inputs may still matter as a pair.
    static vector<int> support(Table on, Table off, const vector<int> &order) {
        vector<int> kept;
        for (size_t i = order.size(); i--;) {
            int v = order[i];
            if (depends(on, off, v)) { kept.push_back(v); continue; }
            for (Table *t : {&on, &off}) for (int w = 0; w < words; w++) {
                if (v < 6) (*t)[w] |= ((*t)[w] & PATTERN[v]) >> (1 << v) | ((*t)[w] & ~PATTERN[v]) << (1 << v);
                else if (!(w >> (v - 6) & 1)) (*t)[w] = (*t)[w | 1 << (v - 6)] |= (*t)[w];
            }
        }
        reverse(kept.begin(), kept.end());
        return kept;
    }
    int tree(vector<int> v, bool any) {  // earliest first
        if (v.empty()) return !any;
        for (int &x : v) x ^= any;
        while (v.size() > 1) {
            stable_sort(v.begin(), v.end(), [&](int a, int b) { return level(a) > level(b); });
            int a = v.back(); v.pop_back(); int b = v.back(); v.pop_back();
            v.push_back(land(a, b));
        }
        return v[0] ^ any;
    }
    int build(const Table &on, const Table &off, int L) {
        if (zero(on)) return 0;
        if (zero(off)) return 1;
        int lit = few(compact(on, off), L);
        if (lit >= 0) return lit;
        vector<int> vars = support(on, off, order);
        spend(words * n);
        if (need_of(vars) > L) throw Stop();
        auto without = [&](int v) { vector<int> r; for (int u : vars) if (u != v) r.push_back(u); return r; };
        // One input: the first of the order, unless both or one of the halves of another are known.
        Table a(words), b(words); int pick = -1, best = -1, high = -1, low = -1;
        auto half = [&](int v, int c) { for (int w = 0; w < words; w++) { u64 x = input(v, w) ^ (c ? 0 : ~0ull); a[w] = on[w] & x; b[w] = off[w] & x; } };
        for (int v : vars) {
            if (arrival[v] > L - 2 || need_of(without(v)) > L - 2) continue;
            half(v, 1); int h = scan(compact(a, b), L - 2);
            half(v, 0); int g = scan(compact(a, b), L - 2);
            int score = ((h >= 0) + (g >= 0)) * 4 + (h >= 0 && h < 2) + (g >= 0 && g < 2);
            if (score > best) { best = score; pick = v; high = h; low = g; }
            if (score >= 9) break;
        }
        if (pick >= 0) {
            if (high < 0) { half(pick, 1); high = build(a, b, L - 2); }
            if (low < 0) { half(pick, 0); low = build(a, b, L - 2); }
            return mux(2 * (pick + 1), high, low);
        }
        // Several inputs at once, the latest ones if the first ones of the order do not fit.
        vector<int> late = vars, sel; int k = 2;
        stable_sort(late.begin(), late.end(), [](int x, int y) { return arrival[x] > arrival[y]; });
        for (; sel.empty(); k++) for (const auto &from : {vars, late}) {
            vector<int> top(from.begin(), from.begin() + k), rest(from.begin() + k, from.end()); int latest = 0;
            for (int v : top) latest = max(latest, arrival[v]);
            if (k + 1 + max(need_of(rest), latest + log2up(k)) <= L) { sel = top; break; }
        }
        k = sel.size();
        vector<int> child(1 << k); int ones = 0;
        for (int c = 0; c < 1 << k; c++) {
            Table p(on), q(off);
            for (int i = 0; i < k; i++) for (int w = 0; w < words; w++) { u64 x = input(sel[i], w) ^ (c >> i & 1 ? 0 : ~0ull); p[w] &= x; q[w] &= x; }
            child[c] = zero(p) && zero(q) ? -1 : build(p, q, L - k - 1);
            ones += (child[c] == 1) - (child[c] == 0);
        }
        int flip = ones > 0; map<int, vector<int>> same; vector<int> terms;
        for (int c = 0; c < 1 << k; c++) if (child[c] >= 0 && child[c] != flip) same[child[c] ^ flip].push_back(c);
        for (auto &group : same) {
            vector<int> codes;
            for (int c : group.second) {
                vector<int> lits; for (int i = 0; i < k; i++) lits.push_back(2 * (sel[i] + 1) ^ !(c >> i & 1));
                codes.push_back(tree(lits, false));
            }
            if (group.first == 1) { terms.insert(terms.end(), codes.begin(), codes.end()); continue; }
            int any = tree(codes, true);
            if (level(any) <= L - k - 1) terms.push_back(land(any, group.first));
            else for (int x : codes) terms.push_back(land(x, group.first));
        }
        return tree(terms, true) ^ flip;
    }
};

struct Result { int depth = 0, ands = 0; vector<int> out; vector<pair<int, int>> gates; };

static Result finish(const Synth &s, const vector<int> &out) {
    Result r; vector<int> id(s.node.size(), -1), stack; int next = n;
    for (int i = 0; i <= n; i++) id[i] = i;
    for (int l : out) { stack.push_back(l >> 1); r.depth = max(r.depth, s.level(l)); }
    vector<char> used(s.node.size());
    while (!stack.empty()) {
        int x = stack.back(); stack.pop_back();
        if (x <= n || used[x]) continue;
        used[x] = 1; stack.push_back(s.gate[x].first >> 1); stack.push_back(s.gate[x].second >> 1);
    }
    auto name = [&](int l) { return 2 * id[l >> 1] + (l & 1); };
    for (int i = n + 1; i < (int)id.size(); i++) if (used[i]) { id[i] = ++next; r.gates.push_back({name(s.gate[i].first), name(s.gate[i].second)}); }
    for (int l : out) r.out.push_back(name(l));
    r.ands = r.gates.size();
    return r;
}

// Nodes of the shared decision diagram that tests the inputs in this order.
static long diagram(const vector<Table> &on, const vector<int> &order) {
    long total = 0; vector<int> layer;
    for (auto &f : on) for (int y = 0; y < 1 << n; y++) {
        int x = 0; for (int i = 0; i < n; i++) x |= (y >> (n - 1 - i) & 1) << order[i];
        layer.push_back(f[x >> 6] >> (x & 63) & 1);
    }
    for (int next = 1; layer.size() > on.size();) {
        unordered_map<u64, int> seen; vector<int> up(layer.size() / 2);
        for (size_t i = 0; i < up.size(); i++) {
            int a = layer[2 * i], b = layer[2 * i + 1], c = a & 1;
            if (a == b) { up[i] = a; continue; }
            auto it = seen.emplace((u64)(a ^ c) << 32 | (unsigned)(b ^ c), next);
            if (it.second) next++, total++;
            up[i] = 2 * it.first->second + c;
        }
        layer.swap(up);
    }
    return total;
}

static bool get(void *p, size_t size) { return fread(p, 1, size, stdin) == size; }

int main() {
    int head[8];
    if (!get(head, sizeof head)) return 2;
    n = head[0]; m = head[1]; cfg.slacks = head[2]; cfg.tries = head[3]; cfg.tops = head[4];
    cfg.nodes = head[5]; cfg.work = head[6] * 1000000L; cfg.total = head[7] * 1000000L;
    vector<int> slacks(cfg.slacks); arrival.resize(n); words = n < 6 ? 1 : 1 << (n - 6);
    if (!get(slacks.data(), 4 * slacks.size()) || !get(arrival.data(), 4 * n)) return 2;
    vector<Table> on(m, Table(words)), off = on;
    for (auto *set : {&on, &off}) for (auto &t : *set) if (!get(t.data(), 8 * words)) return 2;

    vector<int> order(n); iota(order.rbegin(), order.rend(), 0);
    long best = diagram(on, order);
    for (int x = 0; x < n; x++) {  // move one input at a time to its best place
        vector<int> rest, keep = order;
        for (int y : order) if (y != x) rest.push_back(y);
        for (int i = 0; i < n; i++) {
            vector<int> t = rest; t.insert(t.begin() + i, x);
            long size = diagram(on, t);
            if (size < best) { best = size; keep = t; }
        }
        order = keep;
    }
    vector<int> all(n); iota(all.begin(), all.end(), 0);
    int least = 0; Rng rng{1};
    for (int i = 0; i < m; i++) least = max(least, need_of(Synth::support(on[i], off[i], all)));
    set<vector<pair<int, int>>> seen; vector<int> base = order;  // a good order serves the next slack too
    for (int slack : slacks) {
        long ands = cfg.nodes; Result keep; bool found = false;
        for (int t = 0; t < cfg.tries && cfg.total > 0; t++) {
            vector<int> next = base;
            for (int k = t ? 1 + rng.below(2) : 0; k--;) {
                int i = rng.below(n), j = rng.below(n), x = next[i];
                next.erase(next.begin() + i); next.insert(next.begin() + j, x);
            }
            Synth s(next, found ? ands * 13 / 10 + n + 1 : ands + n + 1, min(cfg.work, cfg.total)); bool done = true; vector<int> out;
            try { for (int i = 0; i < m; i++) out.push_back(s.build(on[i], off[i], least + slack)); } catch (Stop &) { done = false; }
            cfg.total -= s.work;
            if (done) { Result r = finish(s, out); if (!found || r.ands < keep.ands) { keep = r; ands = r.ands; base = next; found = true; } }
            else if (!found) break;
        }
        if (!found || !seen.insert(keep.gates).second) continue;
        printf("%d %d %d", slack, keep.depth, keep.ands);
        for (int l : keep.out) printf(" %d", l);
        for (auto &g : keep.gates) printf(" %d %d", g.first, g.second);
        puts("");
    }
}
