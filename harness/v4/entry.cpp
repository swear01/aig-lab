// Container-only adapter. Call the upstream entry in-process: no extra worker,
// timer, redirection or signal forwarding. The broker charges this process too.
#define main cpu_main
#include "cpu_main.cpp"
#undef main

#include <fcntl.h>
#include <openssl/sha.h>
#include <sys/resource.h>
#include <sys/stat.h>
#include <unistd.h>

#include <chrono>
#include <filesystem>
#include <format>
#include <string>
#include <vector>

namespace fs = std::filesystem;
using namespace std::literals;

static std::string hex(std::string_view bytes) {
  std::string out;
  for (unsigned char c : bytes) out += std::format("{:02x}", c);
  return out;
}

static double now() {
  return std::chrono::duration<double>(std::chrono::system_clock::now().time_since_epoch()).count();
}

static void record(const std::string& line) {
  int fd = open("/agentq/.calls", O_WRONLY | O_CREAT | O_APPEND | O_NOFOLLOW | O_NONBLOCK, 0600);
  if (fd < 0) return;
  struct stat s{};
  if (!fstat(fd, &s) && S_ISREG(s.st_mode) && s.st_size < (16 << 20)) {
    auto ignored = write(fd, line.data(), line.size());
    (void)ignored;
  }
  close(fd);
}

static std::string contents(const fs::path& path) {
  int fd = open(path.c_str(), O_RDONLY | O_NOFOLLOW | O_NONBLOCK);
  if (fd < 0) return {};
  struct stat s{};
  std::string data;
  if (!fstat(fd, &s) && S_ISREG(s.st_mode) && s.st_size > 0 && s.st_size <= (8 << 20)) {
    data.resize(s.st_size);
    if (read(fd, data.data(), data.size()) != s.st_size) data.clear();
  }
  close(fd);
  return data;
}

int main(int argc, char** argv) {
  std::vector<std::string_view> args(argv + 1, argv + argc);
  bool run = !args.empty() && args.front() == "run";
  bool help = (args.size() == 1 && args.front() == "--help") ||
              (run && args.size() > 1 && args[1] == "--help");
  bool list = run && args.size() == 3 && args[1] == "search" && args[2] == "--settings";
  std::string key = std::format("{}:{}", getpid(), now());
  fs::path dir = "front";
  bool fresh = false;
  try {
    std::string line = "start " + key;
    for (size_t i = 0; i < args.size(); ++i) {
      line += " " + hex(args[i]);
      if (args[i] == "--out" && i + 1 < args.size()) dir = args[i + 1];
    }
    record(line + "\n");
    fresh = run && !help && !list && !fs::exists(dir / "summary.json");
  } catch (...) {}  // Diagnostics must not decide whether a command succeeds.
  std::vector<char*> call(argv, argv + argc);
  char isolated[] = "--no-sandbox";
  if (run && args.size() > 1 && !help && !list) call.insert(call.begin() + 2, isolated);
  int code = cpu_main(call.size(), call.data());
  if (help && !code)
    std::puts("Container build: --no-sandbox is applied automatically. Filesystem and network "
              "isolation are provided by the container. CPU only.");
  try {
    double cpu = 0;
    for (int who : {RUSAGE_SELF, RUSAGE_CHILDREN}) {
      rusage r{};
      getrusage(who, &r);
      for (auto t : {r.ru_utime, r.ru_stime}) cpu += t.tv_sec + 1e-6 * t.tv_usec;
    }
    std::string end = std::format("end {} {} {} {}", key, now(), code, cpu);
    if (fresh) {
      auto report = contents(dir / "summary.json");
      if (!report.empty()) {
        auto err = report.find("\"error\":");
        if (err != report.npos && code) end += " !" + hex(report.substr(err, 384));
        // Only names emitted by the tool; no directory walk or external helper.
        for (size_t pos = 0; (pos = report.find("\"file\":\"d", pos)) != report.npos;) {
          pos += 8;
          auto stop = report.find_first_not_of("0123456789", pos + 1);
          if (stop == report.npos || report.compare(stop, 5, ".aig\"")) continue;
          auto data = contents(dir / report.substr(pos, stop + 4 - pos));
          unsigned char digest[SHA256_DIGEST_LENGTH];
          if (!data.empty() && SHA256(reinterpret_cast<const unsigned char*>(data.data()), data.size(), digest))
            end += " " + hex({reinterpret_cast<char*>(digest), sizeof digest});
        }
      }
    }
    record(end + "\n");
  } catch (...) {}
  return code;
}
