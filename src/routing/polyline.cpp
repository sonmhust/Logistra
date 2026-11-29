#include "routing/polyline.h"
#include <cmath>
#include <cstdint>

namespace {

static void encodeValue(int64_t val, std::string& out) {
    int64_t v = (val < 0) ? ~(val << 1) : (val << 1);
    while (v >= 0x20) {
        out.push_back(static_cast<char>((0x20 | (v & 0x1F)) + 63));
        v >>= 5;
    }
    out.push_back(static_cast<char>(v + 63));
}

static int64_t decodeValue(const std::string& encoded, size_t& idx) {
    int64_t result = 0;
    int shift = 0;
    while (idx < encoded.size()) {
        int64_t b = static_cast<unsigned char>(encoded[idx++]) - 63;
        result |= (b & 0x1F) << shift;
        shift += 5;
        if (b < 0x20) break;
    }
    return (result & 1) ? ~(result >> 1) : (result >> 1);
}

} // namespace

std::string encodePolyline(const std::vector<std::pair<double, double>>& coords) {
    std::string out;
    out.reserve(coords.size() * 4);

    int64_t prev_lat = 0;
    int64_t prev_lon = 0;

    for (const auto& pt : coords) {
        int64_t lat_e5 = static_cast<int64_t>(std::llround(pt.first * 1e5));
        int64_t lon_e5 = static_cast<int64_t>(std::llround(pt.second * 1e5));

        encodeValue(lat_e5 - prev_lat, out);
        encodeValue(lon_e5 - prev_lon, out);

        prev_lat = lat_e5;
        prev_lon = lon_e5;
    }
    return out;
}

std::vector<std::pair<double, double>> decodePolyline(const std::string& encoded) {
    std::vector<std::pair<double, double>> coords;
    size_t idx = 0;
    int64_t lat = 0;
    int64_t lon = 0;

    while (idx < encoded.size()) {
        lat += decodeValue(encoded, idx);
        if (idx > encoded.size()) break;
        lon += decodeValue(encoded, idx);
        coords.emplace_back(static_cast<double>(lat) * 1e-5,
                            static_cast<double>(lon) * 1e-5);
    }
    return coords;
}
