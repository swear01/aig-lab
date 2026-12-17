#include <algorithm>
#include <sstream>
#include <pybind11/pybind11.h>
#include <mockturtle/networks/aig.hpp>
#include <mockturtle/io/write_aiger.hpp>

namespace py = pybind11;
using Graph = mockturtle::aig_network;

PYBIND11_MODULE(lab_aig, m) {
    py::class_<Graph::signal>(m, "Signal");
    py::class_<Graph>(m, "Graph")
        .def(py::init<>())
        .def("input", [](Graph& g) { return g.create_pi(); })
        .def("and_", [](Graph& g, Graph::signal a, Graph::signal b) { return g.create_and(a, b); })
        .def("not_", [](Graph& g, Graph::signal a) { return g.create_not(a); })
        .def("output", [](Graph& g, Graph::signal a) { g.create_po(a); })
        .def_property_readonly("ands", [](const Graph& g) { return g.num_gates(); })
        .def("aiger", [](const Graph& g) {
            std::ostringstream os;
            mockturtle::write_aiger(g, os);
            return py::bytes(os.str());
        });
}
