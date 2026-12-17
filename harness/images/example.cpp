#include <mockturtle/networks/aig.hpp>
#include <kitty/dynamic_truth_table.hpp>
#include <bill/sat/solver.hpp>
#include <lorina/aiger.hpp>
#include <percy/percy.hpp>

int main() {
    percy::bsat_wrapper sat;
    sat.set_nr_vars(2);
    mockturtle::aig_network graph;
    auto a = graph.create_pi();
    auto b = graph.create_pi();
    graph.create_po(graph.create_and(a, b));
    return sat.nr_vars() != 2 || graph.num_gates() != 1;
}
