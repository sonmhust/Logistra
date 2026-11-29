#pragma once
#include <string>
#include <utility>
#include <vector>

// Mã hóa danh sách tọa độ (lat, lon) sang Google Encoded Polyline (precision 5: 1e-5°).
// Giảm 10-20x kích thước JSON và chi phí serialize trên Python.
std::string encodePolyline(const std::vector<std::pair<double, double>>& coords);

// Giải mã Encoded Polyline (dùng cho kiểm thử đối chứng).
std::vector<std::pair<double, double>> decodePolyline(const std::string& encoded);
