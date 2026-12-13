// Công cụ chuyển đổi trực tiếp data/cch_topo.bin từ phiên bản v1 sang v2
// (gộp tọa độ LatLonPair theo old_id, tách Vùng Nóng / Vùng Lạnh căn lề 4096 bytes,
// tính sẵn lịch phân tầng level_offsets/level_arcs và kiểm chứng khớp FNV-1a checksum).
//
// Cách chạy:
//   repack_cch_topo_v2 [duong_dan_v1] [duong_dan_v2]
// Nếu chỉ truyền 1 đường dẫn (hoặc mặc định data/cch_topo.bin), công cụ ghi ra tệp tạm .v2.tmp
// rồi kiểm tra nạp thử mmap + đối chiếu checksum đạt 100% mới tráo nguyên tử sang tệp đích.

#include "routing/cch_serializer.h"
#include "mmap_util.h"
#include <chrono>
#include <cstdio>
#include <filesystem>
#include <iostream>
#include <string>

namespace fs = std::filesystem;

int main(int argc, char* argv[]) {
    std::string src_path = (argc >= 2) ? argv[1] : "data/cch_topo.bin";
    std::string dst_path = (argc >= 3) ? argv[2] : src_path;
    bool in_place = (fs::weakly_canonical(src_path) == fs::weakly_canonical(dst_path));
    std::string tmp_path = in_place ? (dst_path + ".v2.tmp") : dst_path;

    std::cout << "[repack] Reading source topology: " << src_path << "\n";
    auto t0 = std::chrono::steady_clock::now();

    CCHTopology topo_src;
    VecOrSpan<LatLonPair> coords_src;
    double bounds_src[6] = {};
    std::string err;
    if (!loadCCHTopologyMapped(topo_src, coords_src, bounds_src, src_path, &err)) {
        std::cerr << "[repack] ERROR loading source: " << err << "\n";
        return 1;
    }
    const uint64_t ck_src = computeCCHTopologyChecksum(topo_src);
    std::cout << "[repack] Loaded nodes=" << topo_src.num_nodes
              << " arcs=" << topo_src.num_arcs
              << " pre_triangles=" << topo_src.pre_triangles.size()
              << " checksum=0x" << std::hex << ck_src << std::dec << "\n";

    std::vector<double> lat_old(topo_src.num_nodes, 0.0), lon_old(topo_src.num_nodes, 0.0);
    for (uint32_t i = 0; i < topo_src.num_nodes; ++i) {
        lat_old[i] = coords_src[i].lat;
        lon_old[i] = coords_src[i].lon;
    }
    // Giải phóng ánh xạ tệp nguồn trước khi ghi đè
    topo_src.mapped_file.reset();
    coords_src.clear();

    std::cout << "[repack] Writing 4KB-aligned v2 Hot/Cold topology to: " << tmp_path << "\n";
    if (!saveCCHTopology(topo_src, lat_old, lon_old, tmp_path)) {
        std::cerr << "[repack] ERROR writing v2 topology to: " << tmp_path << "\n";
        return 1;
    }

    // Mở lại bằng mmap để kiểm chứng toàn vẹn từng trường và FNV-1a checksum
    setRoutingMmapOverride(1);
    CCHTopology topo_v2;
    VecOrSpan<LatLonPair> coords_v2;
    double bounds_v2[6] = {};
    if (!loadCCHTopologyMapped(topo_v2, coords_v2, bounds_v2, tmp_path, &err)) {
        std::cerr << "[repack] ERROR verifying v2 mmap load: " << err << "\n";
        return 1;
    }
    // Bắt buộc tính lại FNV-1a 64-bit trực tiếp từ các trang mmap trên đĩa ở bước repack
    topo_v2.cached_topo_checksum = 0;
    const uint64_t ck_v2 = computeCCHTopologyChecksum(topo_v2);
    if (!topo_v2.isMapped() || !coords_v2.isMapped() || ck_v2 != ck_src) {
        std::cerr << "[repack] ERROR verification mismatch (mapped=" << topo_v2.isMapped()
                  << ", ck_v2=0x" << std::hex << ck_v2 << " vs 0x" << ck_src << std::dec << ")\n";
        return 1;
    }
    uint64_t hot_mb  = topo_v2.hot_region_bytes / (1024ULL * 1024ULL);
    uint64_t cold_mb = topo_v2.cold_region_bytes / (1024ULL * 1024ULL);
    topo_v2 = CCHTopology{};
    coords_v2.clear();

    if (in_place) {
        std::error_code ec;
        fs::rename(tmp_path, dst_path, ec);
        if (ec) {
            fs::remove(dst_path, ec);
            ec.clear();
            fs::rename(tmp_path, dst_path, ec);
            if (ec) {
                std::cerr << "[repack] ERROR replacing destination file: " << ec.message() << "\n";
                return 1;
            }
        }
    }

    double sec = std::chrono::duration<double>(std::chrono::steady_clock::now() - t0).count();
    std::cout << "[repack] SUCCESS in " << sec << " s! Hot=" << hot_mb
              << " MiB, Cold=" << cold_mb << " MiB (checksum 100% preserved).\n";
    return 0;
}
