#include "routing/weather_grid.h"
#include <algorithm>
#include <cmath>

WeatherGrid WeatherGrid::build(double min_la, double max_la,
                               double min_lo, double max_lo,
                               double cell_deg)
{
    WeatherGrid g;
    g.min_lat = min_la;
    g.max_lat = std::max(max_la, min_la + cell_deg);
    g.min_lon = min_lo;
    g.max_lon = std::max(max_lo, min_lo + cell_deg);
    g.cell_size_deg = (cell_deg > 1e-5) ? cell_deg : 0.1;

    g.rows = static_cast<uint32_t>(std::max(1.0, std::ceil((g.max_lat - g.min_lat) / g.cell_size_deg)));
    g.cols = static_cast<uint32_t>(std::max(1.0, std::ceil((g.max_lon - g.min_lon) / g.cell_size_deg)));
    return g;
}

uint32_t WeatherGrid::getCellId(double lat, double lon) const {
    if (rows == 0 || cols == 0) return 0;
    double rf = std::floor((lat - min_lat) / cell_size_deg);
    double cf = std::floor((lon - min_lon) / cell_size_deg);
    int64_t r = static_cast<int64_t>(rf);
    int64_t c = static_cast<int64_t>(cf);
    if (r < 0) r = 0;
    if (r >= static_cast<int64_t>(rows)) r = static_cast<int64_t>(rows) - 1;
    if (c < 0) c = 0;
    if (c >= static_cast<int64_t>(cols)) c = static_cast<int64_t>(cols) - 1;
    return static_cast<uint32_t>(r) * cols + static_cast<uint32_t>(c);
}

WeatherCellBBox WeatherGrid::getCellBBox(uint32_t cell_id) const {
    WeatherCellBBox b{};
    if (rows == 0 || cols == 0) return b;
    uint32_t cid = std::min(cell_id, numCells() - 1);
    uint32_t r = cid / cols;
    uint32_t c = cid % cols;
    b.cell_id = cid;
    b.min_lat = min_lat + r * cell_size_deg;
    b.max_lat = b.min_lat + cell_size_deg;
    b.min_lon = min_lon + c * cell_size_deg;
    b.max_lon = b.min_lon + cell_size_deg;
    b.center_lat = 0.5 * (b.min_lat + b.max_lat);
    b.center_lon = 0.5 * (b.min_lon + b.max_lon);
    return b;
}

std::vector<uint32_t> WeatherGrid::assignEdges(
    const std::vector<std::pair<double, double>>& edge_midpoints) const
{
    std::vector<uint32_t> cells(edge_midpoints.size(), 0);
    for (size_t i = 0; i < edge_midpoints.size(); ++i) {
        cells[i] = getCellId(edge_midpoints[i].first, edge_midpoints[i].second);
    }
    return cells;
}
