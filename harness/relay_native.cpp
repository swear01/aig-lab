// Stateless C ABI for ctypes.CDLL. Each call owns its simulation and RNG;
// the Python worker retains the front and commits only before its cutoff.
#include <algorithm>
#include <chrono>
#include <cstdint>
#include <numeric>
#include <random>
#include <stdexcept>
#include <utility>
#include <vector>

#include "relay_aiger.h"
#include "relay_walk.h"

namespace {
using Word = uint64_t;
using Bits = std::vector<Word>;
struct Limits { int targets, divisors, outer, windows, repairs, wide, sides, slack, checks; };
struct Result {
    Move move;
    uint64_t targets = 0, pairs = 0, windows = 0, wide = 0, constraints = 0;
};
Word neg(int lit) { return Word(0) - (lit & 1); }
bool any(const Bits& bits) {
    return std::any_of(bits.begin(), bits.end(), [](Word x){ return x != 0; });
}

class Scan {
    int n, count, words;
    const Gate *gate;
    Ids outputs, level, users;
    std::vector<Ids> children;
    std::vector<Bits> values, scratch;
    std::vector<bool> changed;
    Limits limits;
    Clock::time_point end;
    std::mt19937 rng;
    Result& result;

    bool expired() const { return Clock::now() >= end; }
    Word read(int lit, int i) const { return values[lit/2][i] ^ neg(lit); }
    const Bits& current(int k) const { return changed[k] ? scratch[k] : values[k]; }

    // Re-evaluate only gates reached by a changed input. Rejoining paths
    // are simulated together; the same scratch rows serve successive flips.
    bool simulate(int k, Bits& out) {
        const auto [a,b] = gate[k];
        const auto &x = current(a/2), &y = current(b/2);
        Word diff = 0;
        for (int i = 0; i < words; ++i) {
            out[i] = (x[i] ^ neg(a)) & (y[i] ^ neg(b));
            diff |= out[i] ^ values[k][i];
        }
        return diff != 0;
    }

public:
    Scan(int inputs, int nodes, const Gate* gates, const int* roots, int m,
         const Limits& cfg, uint32_t seed, double seconds, Result& stats)
        : n(inputs), count(nodes), words(((1 << n)+63)/64), gate(gates),
          outputs(roots, roots+m), level(count), users(count), children(count),
          values(count), scratch(count), changed(count), limits(cfg),
          end(Clock::now()+std::chrono::duration_cast<Clock::duration>(std::chrono::duration<double>(seconds))),
          rng(seed), result(stats) {
        // Inputs below six bits repeat their table to fill a word.
        for (int k = 0; k < count; ++k) {
            values[k].resize(words);
            if (!k) continue;
            if (k <= n) {
                if (k <= 6) {
                    Word pattern = 0;
                    for (int j = 0; j < 64; ++j)
                        pattern |= Word((j >> (k-1)) & 1) << j;
                    std::fill(values[k].begin(), values[k].end(), pattern);
                } else {
                    for (int i = 0; i < words; ++i)
                        values[k][i] = Word(0) - ((i >> (k-7)) & 1);
                }
                continue;
            }
            const auto [a,b] = gate[k];
            if (a < 0 || b < 0 || a/2 >= k || b/2 >= k) throw std::invalid_argument("gate");
            level[k] = 1 + std::max(level[a/2],level[b/2]);
            for (int child : {a/2,b/2}) {
                ++users[child];
                children[child].push_back(k);
            }
            simulate(k, values[k]);
        }
        for (int x : outputs) {
            if (x < 0 || x/2 >= count) throw std::invalid_argument("output");
            ++users[x/2];
        }
    }

    Bits care(int u, int v = 0) {
        std::fill(changed.begin(), changed.end(), false);
        for (int k = n+1; k < count; ++k) {
            if (k == u || k == v) {
                scratch[k].resize(words);
                for (int i = 0; i < words; ++i) scratch[k][i] = ~values[k][i];
                changed[k] = true;
            } else if (changed[gate[k].a/2] || changed[gate[k].b/2]) {
                scratch[k].resize(words);
                changed[k] = simulate(k, scratch[k]);
            }
        }
        Bits mask(words);
        for (int lit : outputs) {
            int k = lit/2;
            if (changed[k])
                for (int i = 0; i < words; ++i) mask[i] |= scratch[k][i] ^ values[k][i];
        }
        return mask;
    }

    // The first word with any required one determines the only possible
    // polarity. Reject on the first uncovered bit, before testing pairs.
    Ids factors(const Ids& pool, const Bits& ones, int max_level) const {
        Ids candidates;
        int p = 0;
        while (p < words && !ones[p]) ++p;
        for (int k : pool) {
            if (level[k] > max_level) continue;
            if (p == words) {
                candidates.push_back(2*k);
                candidates.push_back(2*k+1);
                continue;
            }
            int lit = 2*k + ((values[k][p] & ones[p]) == 0);
            int i = p;
            while (i < words && !(ones[i] & ~read(lit, i))) ++i;
            if (i == words) candidates.push_back(lit);
        }
        return candidates;
    }

    bool disjoint(int x, int y, const Bits& zeros) const {
        for (int i = 0; i < words; ++i)
            if (read(x,i) & read(y,i) & zeros[i]) return false;
        return true;
    }

private:
    Ids pool_for(int u, int v) {
        Ids pool;
        int cap = v ? std::min(level[u],level[v]) : level[u];
        for (int k = 0; k < count; ++k)
            if (k != u && k != v && level[k] <= cap) pool.push_back(k);
        std::shuffle(pool.begin(),pool.end(),rng);
        if (int(pool.size()) > limits.divisors) pool.resize(limits.divisors);
        return pool;
    }

    // Original gates are dense and live. Protect the replacement's leaves,
    // then dereference removed roots to count exactly how many gates die.
    int gain(const Move& move) const {
        Ids refs = users;
        int saved = 0;
        auto protect = [&](Expr e) {
            if (e.x/2 < count) ++refs[e.x/2];
            if (e.y >= 0) {
                if (e.y/2 < count) ++refs[e.y/2];
                --saved;
            }
        };
        if (move.product.y >= 0) protect(move.product);
        if (move.extension >= 0) { ++refs[move.extension/2]; --saved; }
        protect(move.first);
        Ids stack{move.u};
        if (move.outer >= 0) { ++refs[move.outer/2]; --saved; }
        if (move.v) { protect(move.second); stack.push_back(move.v); }
        while (!stack.empty()) {
            int k = stack.back();
            stack.pop_back();
            ++saved;
            for (int x : {gate[k].a, gate[k].b})
                if (x/2 > n && !--refs[x/2]) stack.push_back(x/2);
        }
        return saved;
    }

    bool offer(Move move, bool walk) {
        int delta = gain(move);
        if (delta > 0) { result.move = move; return true; }
        if (walk && !result.move.u) result.move = move;
        return false;
    }

    bool original(int k, int x, int y) const {
        auto [a,b] = gate[k];
        return (a == x && b == y) || (a == y && b == x);
    }

    // Callback returns true to stop enumeration.
    template<class Accept>
    bool pairs(const Ids& lits, const Bits& zeros, Accept accept) {
        for (int i = 0; i < int(lits.size()) && !expired(); ++i)
            for (int j = 0; j < i; ++j) {
                ++result.pairs;
                if (disjoint(lits[i],lits[j],zeros) && accept(lits[i],lits[j])) return true;
            }
        return false;
    }

    void singles() {
        Ids order(count-n-1);
        std::iota(order.begin(),order.end(),n+1);
        std::shuffle(order.begin(),order.end(),rng);
        std::stable_partition(order.begin(),order.end(),[&](int k){
            return users[gate[k].a/2] <= 1 || users[gate[k].b/2] <= 1;
        });
        for (int k : order) {
            if (result.targets >= unsigned(limits.targets) || expired()) return;
            ++result.targets;
            Bits mask = care(k), ones(words), zeros(words);
            auto pool = pool_for(k,0);
            for (int phase : {0,1}) {
                for (int i = 0; i < words; ++i) {
                    ones[i] = mask[i] & (values[k][i] ^ neg(phase));
                    zeros[i] = mask[i] ^ ones[i];
                }
                if (!any(ones) || !any(zeros)) {
                    result.move = {k,{int(any(ones)), -1, phase}};
                    return;
                }
                auto f = factors(pool,ones,level[k]);
                for (int x : f)
                    if (disjoint(x,1,zeros)) {
                        result.move = {k,{x,-1,phase}};
                        return;
                    }
                f.erase(std::remove_if(f.begin(),f.end(),[&](int x){
                    return level[x/2] >= level[k];
                }),f.end());
                std::shuffle(f.begin(),f.end(),rng);
                auto attempt = [&](const Ids& inner, const Bits& off, int outer) {
                    bool improved = false;
                    pairs(inner,off,[&](int x, int y) {
                        if (outer < 0 && !phase && original(k,x,y)) return false;
                        improved = offer({k,{x,y,phase},outer},true);
                        return true;
                    });
                    return improved;
                };
                if (attempt(f,zeros,-1)) return;
                Bits residual(words);
                for (int j = 0; j < std::min(int(f.size()),limits.outer) && !expired(); ++j) {
                    for (int i = 0; i < words; ++i) residual[i] = read(f[j],i) & zeros[i];
                    if (attempt(factors(pool,residual,level[k]-2),ones,f[j])) return;
                }
            }
        }
    }

    template<class Accept>
    bool candidates(const Ids& pool, int u, const Bits& target, const Bits& mask, Accept accept) {
        for (int phase : {0,1}) {
            Bits ones(words), zeros(words);
            for (int i = 0; i < words; ++i) {
                ones[i] = mask[i] & (target[i] ^ neg(phase));
                zeros[i] = mask[i] ^ ones[i];
            }
            auto f = factors(pool,ones,level[u]);
            if (!phase)
                for (int x : f)
                    if (disjoint(x,1,zeros) && accept(Expr{x})) return true;
            f.erase(std::remove_if(f.begin(),f.end(),[&](int x){
                return x < 2 || level[x/2] >= level[u];
            }),f.end());
            if (pairs(f,zeros,[&](int x, int y){
                return x/2 != y/2 && !original(u,x,y) && accept(Expr{x,y,phase});
            })) return true;
        }
        return false;
    }

    bool repair(int u, int v, const Bits& cu, const Bits& cv, const Bits& both) {
        Bits fixed(words);
        for (int i = 0; i < words; ++i) fixed[i] = cu[i] & both[i];
        if (fixed == cu) return false;
        auto pool = pool_for(u,v);
        std::stable_partition(pool.begin(),pool.end(),[&](int k){
            return k == gate[u].a/2 || k == gate[u].b/2 || k == gate[v].a/2 || k == gate[v].b/2;
        });
        Bits target(words), mask(words);
        int tried = 0;
        bool improved = false;
        candidates(pool,u,values[u],fixed,[&](Expr first){
            if (expired() || tried >= limits.repairs) return true;
            Word required = 0;
            for (int i = 0; i < words; ++i) {
                Word x = read(first.x,i);
                if (first.y >= 0) x &= read(first.y,i);
                Word delta = values[u][i] ^ x ^ neg(first.phase);
                Word flip = delta & cu[i];
                required |= flip;
                target[i] = values[v][i] ^ flip;
                mask[i] = flip | (delta & both[i]) | (~delta & cv[i]);
            }
            if (!required) return false;
            ++tried;
            candidates(pool,v,target,mask,[&](Expr second){
                improved = offer({u, first, -1, v, second},true);
                return true;
            });
            return improved;
        });
        return improved;
    }

    bool independent(int a, int b) const {
        if (a == b) return false;
        if (a < b) std::swap(a,b);
        if (level[a] <= level[b]) return true;
        Ids stack{a};
        std::vector<bool> seen(count);
        while (!stack.empty()) {
            int k = stack.back();
            stack.pop_back();
            for (int x : {gate[k].a/2,gate[k].b/2}) {
                if (x == b) return false;
                if (x > b && level[x] > level[b] && !seen[x]) {
                    seen[x] = true;
                    stack.push_back(x);
                }
            }
        }
        return true;
    }

    struct Side {
        int lit, phase, invert;
        int cost() const { return lit != 1; }
        Expr expr(int pivot) const {
            return cost() ? Expr{lit,pivot^invert,phase} : Expr{pivot^invert,-1,phase};
        }
    };

    // Each root becomes ((P xor invert) & lit) xor phase. lit=1 taps
    // the new shared signal directly. Filter side inputs on the assignments
    // where no choice of the other output can mask a wrong root.
    std::vector<Side> sides(int u, const Ids& pool, const Bits& cu, const Bits& both) {
        std::vector<Side> out;
        Bits required(words);
        for (int phase : {0,1}) {
            for (int i = 0; i < words; ++i)
                required[i] = cu[i] & both[i] & (values[u][i] ^ neg(phase));
            auto cover = factors(pool,required,level[u]+limits.slack-1);
            int taken = 0;
            for (int x : cover) {
                if (x < 2) continue;
                out.push_back({x,phase,0});
                out.push_back({x,phase,1});
                if (++taken == limits.sides) break;
            }
            out.push_back({1,phase,0});
        }
        std::shuffle(out.begin(),out.end(),rng);
        return out;
    }

    bool shared(int u, int v, const Bits& cu, const Bits& cv, const Bits& both) {
        // Even in a depth-relaxed walk, never admit descendants as divisors.
        auto pool = pool_for(u,v);
        std::stable_partition(pool.begin(),pool.end(),[&](int k) {
            return k == gate[u].a/2 || k == gate[u].b/2 || k == gate[v].a/2 || k == gate[v].b/2;
        });
        auto left = sides(u,pool,cu,both), right = sides(v,pool,cv,both);
        Bits ones(words), zeros(words), inner(words);
        for (auto a : left) for (auto b : right) {
            if (expired()) return false;
            if (!a.cost() && !b.cost()) continue;
            int cap = std::min(level[u]-a.cost(),level[v]-b.cost()) + limits.slack;
            if (cap < 1) continue;
            ++result.constraints;
            // Evaluate both possible values of P. A failing P=0 forces
            // a one, and vice versa. Neither failure means a don't-care.
            int i = 0;
            for (; i < words; ++i) {
                auto fail = [&](int p) {
                    Word du = values[u][i] ^ neg(a.phase) ^ (neg(p^a.invert) & read(a.lit,i));
                    Word dv = values[v][i] ^ neg(b.phase) ^ (neg(p^b.invert) & read(b.lit,i));
                    return (du & ~dv & cu[i]) | (~du & dv & cv[i]) | (du & dv & both[i]);
                };
                ones[i] = fail(0);
                zeros[i] = fail(1);
                if (ones[i] & zeros[i]) break;
            }
            if (i != words || !any(ones) || !any(zeros)) continue;
            auto try_pairs = [&](const Ids& lits, const Bits& off, int extension) {
                bool improved = false;
                int checks = 0;
                pairs(lits,off,[&](int x, int y) {
                    if (x < 2 || y < 2 || x/2 == y/2) return false;
                    // gain copies the full reference vector. Keep the first fallback,
                    // but try later legal pairs up to the configured cost per factor set.
                    int pivot = 2*(count+int(extension >= 0));
                    Move move{u,a.expr(pivot),-1,v,b.expr(pivot),{x,y},extension};
                    int saved = gain(move);
                    if (saved > 0) {
                        result.move = move;
                        improved = true;
                    } else if (!result.move.u) {
                        result.move = move;
                    }
                    return improved || ++checks >= limits.checks;
                });
                return improved;
            };
            auto f = factors(pool,ones,cap-1);
            if (try_pairs(f,zeros,-1)) return true;
            if (cap < 2) continue;
            // P = z & ~(x & y). Only required zeros covered by z
            // need to be covered by the inner conjunction.
            int tried = 0;
            for (int z : f) {
                if (z < 2) continue;
                if (tried++ >= limits.outer || expired()) break;
                for (int j = 0; j < words; ++j) inner[j] = read(z,j) & zeros[j];
                if (any(inner) && try_pairs(factors(pool,inner,cap-2),ones,z)) return true;
            }
        }
        return false;
    }

    void joints() {
        std::vector<std::pair<int,int>> roots;
        for (int k = 1; k < count; ++k) {
            if (k > n && gate[k].a/2 > n && gate[k].b/2 > n)
                roots.emplace_back(gate[k].a/2,gate[k].b/2);
            const auto& f = children[k];
            for (int i = 0; i < int(f.size()); ++i)
                for (int j = std::max(0,i-limits.windows); j < i; ++j)
                    roots.emplace_back(f[i],f[j]);
        }
        if (limits.wide) {
            // Reconvergent cones with a grandchild in common can share
            // more than an immediate fanin. Sample one pair per signal.
            for (int k = 1; k < count; ++k) {
                auto& f = children[k];
                if (f.size() < 2) continue;
                auto pick = [&](const Ids& s) {
                    return s[std::uniform_int_distribution<int>(0,int(s.size())-1)(rng)];
                };
                int x = pick(f), y = pick(f);
                if (x != y && !children[x].empty() && !children[y].empty())
                    roots.emplace_back(pick(children[x]),pick(children[y]));
            }
        }
        std::shuffle(roots.begin(),roots.end(),rng);
        for (auto [a,b] : roots) {
            if (result.windows >= unsigned(limits.windows) || expired()) return;
            if (!independent(a,b)) continue;
            ++result.windows;
            auto ca = care(a), cb = care(b), both = care(a,b);
            if (result.wide < unsigned(limits.wide)) {
                ++result.wide;
                if (shared(a,b,ca,cb,both)) return;
            }
            if (repair(a,b,ca,cb,both) || repair(b,a,cb,ca,both)) return;
        }
    }

public:
    void run() {
        if (limits.windows) joints();
        // A more expensive bridge is a fallback, not a reason to skip
        // a profitable ordinary substitution in this same window.
        if (!result.move.u || (result.move.product.y >= 0 && gain(result.move) <= 0)) singles();
    }
};
} // namespace

// Python owns both buffers. The output capacity accounts for four new gates,
// renumbering all deltas to three bytes and longer decimal PO literals.
extern "C" int search_v3(const char* data, size_t size, const int* args, uint32_t seed,
                      double seconds, uint64_t* stats, char* output, size_t capacity) {
    try {
        Circuit c(data,size);
        Limits limits{args[0],args[1],args[2],args[3],args[4],args[5],args[6],args[7],args[8]};
        Result result;
        Scan(c.inputs,c.gates.size(),c.gates.data(),c.roots.data(),c.roots.size(),
             limits,seed,seconds,result).run();
        stats[0] = result.targets;
        stats[1] = result.pairs;
        stats[2] = result.windows;
        stats[8] = result.wide;
        stats[9] = result.constraints;
        auto& move = result.move;
        stats[10] = move.product.y < 0 ? 0 : 1 + int(move.extension >= 0)
            + int(move.first.y >= 0) + int(move.second.y >= 0);
        if (!move.u) return 0;
        int area, depth;
        stats[3] = c.gates.size() - c.inputs - 1;
        stats[4] = move.v != 0;
        stats[5] = move.first.y < 0;
        c.replace(move);
        auto graph = c.encode(area,depth,move.product.y >= 0);
        if (graph.size() > capacity) return -1;
        stats[6] = area;
        stats[7] = depth;
        std::copy(graph.begin(),graph.end(),output);
        return int(graph.size());
    } catch (...) { return -1; }
}

static walk::Settings walk_settings(const int* args, double uphill, double seconds) {
    return {args[0],args[1],args[2],args[3],args[4],args[5],args[6],uphill,seconds};
}

// Random walk on a resident graph, see relay_walk.h. Returns the smallest graph seen.
extern "C" int walk_v1(const char* data, size_t size, const int* args, double uphill, int depth, uint64_t seed,
                       double seconds, uint64_t* stats, char* output, size_t capacity) {
    try {
        walk::Walk w(Circuit(data,size),depth,walk_settings(args,uphill,seconds),seed);
        int area, reached;
        auto graph = w.run().encode(area,reached);
        if (graph.size() > capacity) return -1;
        stats[0] = area;
        stats[1] = reached;
        stats[2] = w.tried;
        stats[3] = w.taken;
        stats[4] = w.gained;
        stats[5] = w.refuted;
        std::copy(graph.begin(),graph.end(),output);
        return int(graph.size());
    } catch (...) { return -1; }
}

// Differential-test interface: the graph as the walk holds it, as fanin literals of each gate, and
// then the observable patterns of each gate. Returns the number of gates.
extern "C" int walk_care(const char* data, size_t size, uint64_t* out, size_t capacity) {
    try {
        walk::Walk w(Circuit(data,size),0,walk::Settings{},0);
        Circuit c = w.save();
        size_t used = 0;
        auto put = [&](uint64_t x) { if (used == capacity) throw std::length_error("out"); out[used++] = x; };
        for (int x : c.roots) put(x);
        for (int k = c.inputs+1; k < int(c.gates.size()); ++k) { put(c.gates[k].a); put(c.gates[k].b); }
        for (int k = c.inputs+1; k < int(c.gates.size()); ++k)
            for (uint64_t x : w.observe(k)) put(x);
        return w.area();
    } catch (...) { return -1; }
}

// Differential-test interface: the factor pairs of gate k over all earlier signals, as two literals
// each. Returns the number of literals.
extern "C" int walk_pairs(const char* data, size_t size, int k, int conjunction, uint32_t* out, size_t capacity) {
    try {
        walk::Settings all{};
        all.factors = 1 << 30;
        walk::Walk w(Circuit(data,size),0,all,0);
        auto found = w.factor_pairs(k,conjunction);
        if (found.size() > capacity) return -1;
        std::copy(found.begin(),found.end(),out);
        return int(found.size());
    } catch (...) { return -1; }
}

// Differential-test interface: compare full care, factor eligibility, pair
// legality and required level against the Python oracle for arbitrary queries.
extern "C" int probe(const char* data, size_t size, int u, int v, int x, int y,
                     int cap, Word* out, size_t capacity) {
    try {
        Circuit c(data,size);
        int count = c.gates.size();
        if (x < 0 || y < 0 || x/2 >= count || y/2 >= count) return -1;
        Result stats;
        Scan scan(c.inputs,count,c.gates.data(),c.roots.data(),c.roots.size(),{},0,0,stats);
        auto care = scan.care(u,v);
        if (care.size() > capacity) return -1;
        std::copy(care.begin(),care.end(),out);
        auto eligible = scan.factors({x/2,y/2},care,cap);
        bool ok = std::find(eligible.begin(),eligible.end(),x) != eligible.end() &&
                  std::find(eligible.begin(),eligible.end(),y) != eligible.end();
        for (auto& bits : care) bits = ~bits;
        return ok && scan.disjoint(x,y,care);
    } catch (...) { return -1; }
}

// Stable under renumbering and swapping AND inputs. Used only to avoid
// redundant off-front seeds; collisions cannot approve an invalid circuit.
extern "C" uint64_t structure_key(const char* data, size_t size) {
    try {
        Circuit c(data,size);
        auto mix = [](Word x, Word y) {
            return x ^ (y + 0x9e3779b97f4a7c15ULL + (x<<6) + (x>>2));
        };
        std::vector<Word> ids(c.gates.size());
        std::iota(ids.begin(),ids.begin()+c.inputs+1,0);
        auto lit = [&](int x){ return ids[x/2] ^ neg(x); };
        for (int k = c.inputs+1; k < int(ids.size()); ++k) {
            Word x = lit(c.gates[k].a), y = lit(c.gates[k].b);
            ids[k] = mix(std::min(x,y),std::max(x,y));
        }
        Word key = c.inputs;
        for (int x : c.roots) key = mix(key,lit(x));
        return key;
    } catch (...) { return 0; }
}
