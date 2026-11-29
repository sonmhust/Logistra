#pragma once
#include "routing/cch_topology.h"
#include "routing/cch_metric.h"
#include <string>
#include <vector>

// Serialize/Deserialize CCHTopology + tọa độ (lat, lon theo rank_id) ra cch_topo.bin
bool saveCCHTopology(
    const CCHTopology& topo,
    const std::vector<double>& lat_by_old_id,
    const std::vector<double>& lon_by_old_id,
    const std::string& filepath);

bool loadCCHTopology(
    CCHTopology& topo,
    std::vector<double>& lat_by_rank,
    std::vector<double>& lon_by_rank,
    const std::string& filepath);

// Serialize/Deserialize CCHMetric ra cch_metric.bin
bool saveCCHMetric(const CCHMetric& metric, const std::string& filepath);
bool loadCCHMetric(CCHMetric& metric, const std::string& filepath);
