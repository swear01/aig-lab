FROM nvidia/cuda:13.5.0-devel-ubuntu26.04@sha256:d3ef5aa996bda602bdeb1694c96d9bc4cbe1e1250047354650b981f0659c2e2c AS toolchain
SHELL ["/bin/bash", "-euo", "pipefail", "-c"]
RUN rm /etc/apt/sources.list.d/cuda-ubuntu2604-x86_64.list && \
    sed -i 's|http://|https://|g' /etc/apt/sources.list.d/ubuntu.sources && \
    apt-get update && DEBIAN_FRONTEND=noninteractive apt-get install -y --no-install-recommends \
      build-essential bison flex gawk libffi-dev libfl-dev libreadline-dev pkg-config tcl-dev \
      zlib1g-dev ca-certificates curl ninja-build python3 python3-dev python3-numpy pybind11-dev && \
    rm -rf /var/lib/apt/lists/*
RUN curl -fsSL --retry 3 https://github.com/Kitware/CMake/releases/download/v4.4.2/cmake-4.4.2-linux-x86_64.tar.gz -o /tmp/cmake.tar.gz && \
    echo "3ada9a3f5d8a85413579bdd0ea6aa8e8da86efdd6d15c91a1afa517f2021956c  /tmp/cmake.tar.gz" | sha256sum -c - && \
    mkdir -p /opt/cmake && tar -xzf /tmp/cmake.tar.gz -C /opt/cmake --strip-components=1 && \
    rm /tmp/cmake.tar.gz
ENV PATH=/opt/cmake/bin:$PATH


FROM toolchain AS sources
WORKDIR /opt/src
RUN <<'SOURCES'
set -euo pipefail
fetch() {
    local name=$1 project=$2 rev=$3 sha=$4
    shift 4
    curl --retry 3 -fsSL "https://codeload.github.com/$project/tar.gz/$rev" -o /tmp/src.tar.gz
    echo "$sha  /tmp/src.tar.gz" | sha256sum -c -
    mkdir -p "$name"
    tar -xzf /tmp/src.tar.gz -C "$name" --strip-components=1 "$@"
    rm /tmp/src.tar.gz
    printf '%s %s %s\n' "$project" "$rev" "$sha" >> SHA256SUMS.sources
}
fetch abc swear01/abc cfedb1d6c7d9de1994b25d59d7744177ee895da5 \
    2ec0b958d9dd6e0392bc6253940e439cec366dac7e3ef95b008fe74b062a74ef \
    --exclude='abc-cfedb1d6c7d9de1994b25d59d7744177ee895da5/test' --exclude='*/i10.aig' --exclude='*/.github'
fetch yosys YosysHQ/yosys 26b51148a80ea546481cf4f0516be97e4ba251cc \
    dd6412b046fd07f3f00241a3b2a730423c0f47d6fd0fefeed175696389550f90 \
    --exclude='*/tests' --exclude='*/examples' --exclude='*/docs' --exclude='*/.github'
fetch yosys/libs/cxxopts jarro2783/cxxopts 4bf61f08697b110d9e3991864650a405b3dd515d \
    6a198fdd59e95fe8d4e4ba2a5583e72e610e725192e9ccc2a06a23dfc8243a13 \
    --exclude='*/test' --exclude='*/.github'
commit=df398aa547a981cd047ca3b4b06344cd8284a59d
fetch aig swear01/AIG "$commit" 39337240169034526f2171c14163b3c9ea665ec9f2c2959536ca91bfd5d3fd77 \
    "AIG-$commit/CMakeLists.txt" "AIG-$commit/cmake" "AIG-$commit/src" \
    "AIG-$commit/tools/explore/aigdriver.py" "AIG-$commit/tools/explore/objective.py"
fetch cli11 CLIUtils/CLI11 refs/tags/v2.7.2 \
    46eef3101da70852ec7af026e09d485ccee81813331c8c6052d39344443b83da \
    --exclude='*/.github'
fetch cadical arminbiere/cadical refs/tags/rel-3.1.0 \
    187fb83106e8d7964f1d409ebf056f3853105c2a8ec32427472eff734c9ccb01 \
    --exclude='*/test' --exclude='*/.github'
(cd cadical && cmake -P ../aig/cmake/PatchCitten.cmake)
SOURCES
COPY --chmod=755 rebuild /usr/local/bin/rebuild

FROM sources AS build-abc
ARG JOBS
RUN --network=none rebuild abc /opt/src /opt/eda "$JOBS"

FROM sources AS build-yosys
ARG JOBS
RUN --network=none rebuild yosys /opt/src /opt/eda "$JOBS"

FROM sources AS build-aig
ARG JOBS
RUN --network=none mkdir /work && cp -a /opt/src /work/src && rebuild aig /work/src /opt/eda "$JOBS" && cp -a /work/src/build-aig /opt/src/build-aig

FROM sources AS compile
COPY --from=build-abc /opt/eda /opt/eda
COPY --from=build-yosys /opt/eda /opt/eda
COPY --from=build-aig /opt/eda /opt/eda
ENV PATH=/opt/eda/bin:$PATH

FROM sources AS headers
RUN <<'HEADERS'
set -euo pipefail
commit=3f28140c153adcb7888a90a72b9763ea139aa411
sha=2b2d50e10b779b26d065481a48540f6c1424d7cfa31bc7ff5e3c6b8dfb73b08d
curl -fsSL --retry 3 "https://codeload.github.com/lsils/mockturtle/tar.gz/$commit" -o /tmp/lsils.tar.gz
echo "$sha  /tmp/lsils.tar.gz" | sha256sum -c -
mkdir lsils
tar -xzf /tmp/lsils.tar.gz --strip-components=1 -C lsils \
    "mockturtle-$commit"/{LICENSE,include,lib/{kitty,bill,lorina,percy,abcsat,abcesop,abcresub,fmt,json,parallel_hashmap,rang}}
rm /tmp/lsils.tar.gz
printf 'lsils/mockturtle %s %s\n' "$commit" "$sha" > lsils/SHA256SUMS.sources
HEADERS
COPY --chmod=755 lsils-cxx /usr/local/bin/
COPY example.cpp binding.cpp /opt/src/lsils/

FROM headers AS build-headers
RUN --network=none <<'BINDINGS'
set -euo pipefail
lsils-cxx lsils/example.cpp lsils/lib/abcsat/*.cpp -o /tmp/check
/tmp/check
mkdir -p /opt/python
lsils-cxx -O2 -fPIC -shared $(python3-config --includes) lsils/binding.cpp \
    -o "/opt/python/lab_aig$(python3-config --extension-suffix)"
BINDINGS

FROM sources AS build-cadical
ARG JOBS
RUN --network=none cd cadical && ./configure && make -j"$JOBS" && install -Dm755 build/cadical /opt/eda/bin/cadical

FROM compile AS solver
ENV ABC=/opt/eda/bin/abc ABC_RC=/opt/src/abc/abc.rc
COPY --from=build-abc /opt/src/abc /opt/src/abc
COPY --from=build-yosys /opt/src/yosys /opt/src/yosys
COPY --from=build-aig /opt/src/build-aig /opt/src/build-aig
COPY --from=build-cadical /opt/eda/bin/cadical /opt/eda/bin/cadical
COPY --from=headers /opt/src/lsils /opt/src/lsils
COPY --from=headers /usr/local/bin/lsils-cxx /usr/local/bin/
COPY --from=build-headers /opt/python /opt/python
COPY aigtools.py taskaig.py aigsearch.py aigwords.py /opt/python/
COPY aigblocks/*.py /opt/python/aigblocks/
COPY README.txt /opt/eda/README.txt
RUN --network=none <<'CHECKS'
set -euo pipefail
site=$(python3 -I -c 'import sysconfig; print(sysconfig.get_path("platlib"))')
mkdir -p "$site"
printf '%s\n' /opt/python /opt/src/aig/tools/explore > "$site/aig_lab.pth"
cat lsils/SHA256SUMS.sources >> SHA256SUMS.sources
dpkg-query -W > /opt/eda/packages.tsv
sha256sum /opt/eda/bin/{abc,aig,cadical,yosys} /opt/python/*.so /opt/python/aigtools.py /opt/python/taskaig.py /opt/python/aigsearch.py /opt/python/aigwords.py /opt/python/aigblocks/*.py > /opt/eda/SHA256SUMS
abc -q 'version'
yosys -V
echo 'module top(input a,b,output y); assign y=a&b; endmodule' > /tmp/check.v
yosys -q -p 'read_verilog /tmp/check.v; synth -top top; aigmap; write_aiger /tmp/test.aig'
test -s /tmp/test.aig
rm /tmp/check.v /tmp/test.aig
cadical --version
python3 -I -c 'import numpy, lab_aig, aigdriver, objective, aigtools, taskaig, aigsearch, aigwords, aigblocks; g = lab_aig.Graph(); g.output(g.and_(g.input(), g.input())); assert g.ands == 1 and g.aiger().startswith(b"aig ")'
CHECKS
WORKDIR /work
