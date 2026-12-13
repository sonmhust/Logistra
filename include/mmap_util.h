#pragma once

#include <algorithm>
#include <cstddef>
#include <cstdint>
#include <cstdio>
#include <cstring>
#include <initializer_list>
#include <memory>
#include <string>
#include <type_traits>
#include <utility>
#include <vector>

static constexpr size_t ROUTING_PAGE_ALIGN = 4096;

struct LatLonPair {
    double lat = 0.0;
    double lon = 0.0;

    bool operator==(const LatLonPair& o) const noexcept {
        return lat == o.lat && lon == o.lon;
    }
    bool operator!=(const LatLonPair& o) const noexcept {
        return !(*this == o);
    }
};
static_assert(sizeof(LatLonPair) == 16, "LatLonPair must be tightly packed 16 bytes");

inline constexpr uint64_t alignUp4096(uint64_t offset) noexcept {
    return (offset + 4095ULL) & ~4095ULL;
}

// Kiểm tra cờ bật/tắt mmap (mặc định bật = true; có thể tắt qua ROUTING_USE_MMAP=0 để đo A/B).
bool isRoutingMmapEnabled() noexcept;

// Ghi đè chế độ mmap trong tiến trình (-1 = đọc từ biến môi trường, 0 = ép fread, 1 = ép mmap).
void setRoutingMmapOverride(int mode) noexcept;

// Kiểm tra cờ xả cưỡng bức Vùng Lạnh sau customize (ROUTING_EVICT_COLD_PAGES, mặc định tắt = false
// để giữ trang chứng nhân ấm trong Page Cache, tránh Page Fault ngẫu nhiên qua cầu WSL2 9p; bật = 1 trên VPS thiếu RAM).
bool isRoutingColdEvictEnabled() noexcept;
void setRoutingColdEvictOverride(int mode) noexcept;

// Ghi các byte 0 đệm vào FILE* cho tới khi vị trí tệp chạm bội số chẵn của 4096 bytes.
bool writeZeroPaddingTo4096(FILE* f, uint64_t current_offset, uint64_t& out_aligned_offset);

// Lớp RAII quản lý ánh xạ tệp nhị phân chỉ-đọc (POSIX mmap trên Linux / CreateFileMapping trên Windows).
class MappedFile {
public:
    MappedFile() = default;
    ~MappedFile();

    MappedFile(const MappedFile&) = delete;
    MappedFile& operator=(const MappedFile&) = delete;

    MappedFile(MappedFile&& other) noexcept;
    MappedFile& operator=(MappedFile&& other) noexcept;

    static std::shared_ptr<MappedFile> openReadOnly(const std::string& filepath,
                                                    std::string* out_error = nullptr);
    static std::shared_ptr<MappedFile> createReadWrite(const std::string& filepath,
                                                       size_t byte_size,
                                                       std::string* out_error = nullptr);

    void close() noexcept;

    bool valid() const noexcept { return is_open_; }
    bool writable() const noexcept { return writable_; }
    const uint8_t* data() const noexcept { return data_; }
    uint8_t* mutableData() noexcept { return writable_ ? mut_data_ : nullptr; }
    size_t size() const noexcept { return size_; }
    const std::string& path() const noexcept { return path_; }

    // Gợi ý cho nhân hệ điều hành nạp trước / đọc tuần tự / giải phóng khung trang sạch khỏi RAM vật lý.
    void adviseWillNeed(size_t offset = 0, size_t length = 0) const noexcept;
    void adviseSequential(size_t offset = 0, size_t length = 0) const noexcept;
    void adviseDontNeed(size_t offset = 0, size_t length = 0) const noexcept;

private:
    const uint8_t* data_ = nullptr;
    uint8_t* mut_data_ = nullptr;
    size_t size_ = 0;
    bool is_open_ = false;
    bool writable_ = false;
    std::string path_;
#ifdef _WIN32
    void* file_handle_ = nullptr;
    void* map_handle_ = nullptr;
#endif
};

// Mảng lưu trữ kép Zero-Branch trên đường đọc const:
// - Khi nạp qua mmap: ptr_ trỏ thẳng vào vùng MappedFile (vec_ rỗng = 0 byte Heap).
// - Khi dựng đồ thị offline hoặc sửa đổi trong Unit Test: tự động giữ dữ liệu trong vec_ (Copy-on-Write).
template <typename T>
class VecOrSpan {
public:
    using value_type = T;
    using size_type = size_t;
    using iterator = T*;
    using const_iterator = const T*;

    VecOrSpan() noexcept = default;

    VecOrSpan(size_t count, const T& value = T{})
        : vec_(count, value) {
        syncFromVec();
    }

    VecOrSpan(std::initializer_list<T> init)
        : vec_(init) {
        syncFromVec();
    }

    VecOrSpan(const std::vector<T>& v)
        : vec_(v) {
        syncFromVec();
    }

    VecOrSpan(std::vector<T>&& v) noexcept
        : vec_(std::move(v)) {
        syncFromVec();
    }

    VecOrSpan(const VecOrSpan& other) {
        if (other.owner_) {
            ptr_ = other.ptr_;
            mut_ptr_ = other.mut_ptr_;
            size_ = other.size_;
            owner_ = other.owner_;
        } else {
            vec_ = other.vec_;
            syncFromVec();
        }
    }

    VecOrSpan(VecOrSpan&& other) noexcept {
        if (other.owner_) {
            ptr_ = other.ptr_;
            mut_ptr_ = other.mut_ptr_;
            size_ = other.size_;
            owner_ = std::move(other.owner_);
            other.ptr_ = nullptr;
            other.mut_ptr_ = nullptr;
            other.size_ = 0;
        } else {
            vec_ = std::move(other.vec_);
            syncFromVec();
            other.ptr_ = nullptr;
            other.mut_ptr_ = nullptr;
            other.size_ = 0;
        }
    }

    VecOrSpan& operator=(const VecOrSpan& other) {
        if (this == &other) return *this;
        if (other.owner_) {
            vec_.clear();
            vec_.shrink_to_fit();
            ptr_ = other.ptr_;
            mut_ptr_ = other.mut_ptr_;
            size_ = other.size_;
            owner_ = other.owner_;
        } else {
            owner_.reset();
            vec_ = other.vec_;
            syncFromVec();
        }
        return *this;
    }

    VecOrSpan& operator=(VecOrSpan&& other) noexcept {
        if (this == &other) return *this;
        if (other.owner_) {
            vec_.clear();
            vec_.shrink_to_fit();
            ptr_ = other.ptr_;
            mut_ptr_ = other.mut_ptr_;
            size_ = other.size_;
            owner_ = std::move(other.owner_);
            other.ptr_ = nullptr;
            other.mut_ptr_ = nullptr;
            other.size_ = 0;
        } else {
            owner_.reset();
            vec_ = std::move(other.vec_);
            syncFromVec();
            other.ptr_ = nullptr;
            other.mut_ptr_ = nullptr;
            other.size_ = 0;
        }
        return *this;
    }

    VecOrSpan& operator=(const std::vector<T>& v) {
        owner_.reset();
        vec_ = v;
        syncFromVec();
        return *this;
    }

    VecOrSpan& operator=(std::vector<T>&& v) noexcept {
        owner_.reset();
        vec_ = std::move(v);
        syncFromVec();
        return *this;
    }

    // Gắn trực tiếp vào lát cắt bộ nhớ chỉ-đọc của MappedFile (kiểm tra chặt alignof(T)).
    bool bindMapped(std::shared_ptr<const void> owner, const void* raw_ptr, size_t count) {
        if (count == 0) {
            vec_.clear();
            vec_.shrink_to_fit();
            owner_ = std::move(owner);
            ptr_ = nullptr;
            mut_ptr_ = nullptr;
            size_ = 0;
            return true;
        }
        if (!raw_ptr || (reinterpret_cast<uintptr_t>(raw_ptr) % alignof(T)) != 0) {
            return false;
        }
        vec_.clear();
        vec_.shrink_to_fit();
        owner_ = std::move(owner);
        ptr_ = static_cast<const T*>(raw_ptr);
        mut_ptr_ = nullptr;
        size_ = count;
        return true;
    }

    // Gắn trực tiếp vào lát cắt ghi của MappedFile (zero-copy write vào /dev/shm, không Copy-on-Write).
    bool bindMappedWritable(std::shared_ptr<const void> owner, void* raw_ptr, size_t count) {
        if (count == 0) {
            vec_.clear();
            vec_.shrink_to_fit();
            owner_ = std::move(owner);
            ptr_ = nullptr;
            mut_ptr_ = nullptr;
            size_ = 0;
            return true;
        }
        if (!raw_ptr || (reinterpret_cast<uintptr_t>(raw_ptr) % alignof(T)) != 0) {
            return false;
        }
        vec_.clear();
        vec_.shrink_to_fit();
        owner_ = std::move(owner);
        ptr_ = static_cast<const T*>(raw_ptr);
        mut_ptr_ = static_cast<T*>(raw_ptr);
        size_ = count;
        return true;
    }

    // Đường đọc nóng: 0 rẽ nhánh điều kiện, sinh mã máy y hệt truy cập mảng phẳng.
    inline const T& operator[](size_t i) const noexcept { return ptr_[i]; }
    inline const T* data() const noexcept { return ptr_; }
    inline size_t size() const noexcept { return size_; }
    inline bool empty() const noexcept { return size_ == 0; }
    inline const_iterator begin() const noexcept { return ptr_; }
    inline const_iterator end() const noexcept { return ptr_ + size_; }
    inline const_iterator cbegin() const noexcept { return ptr_; }
    inline const_iterator cend() const noexcept { return ptr_ + size_; }
    inline const T& front() const noexcept { return ptr_[0]; }
    inline const T& back() const noexcept { return ptr_[size_ - 1]; }

    inline bool isMapped() const noexcept { return owner_ != nullptr; }
    inline bool isMappedWritable() const noexcept { return owner_ != nullptr && mut_ptr_ != nullptr; }
    inline size_t heapCapacityBytes() const noexcept { return vec_.capacity() * sizeof(T); }

    std::vector<T> toVector() const {
        if (size_ == 0) return {};
        return std::vector<T>(ptr_, ptr_ + size_);
    }

    // Đường sửa đổi tường minh: KHÔNG bao giờ tự động Copy-on-Write ngầm trong operator[] / data() / begin()
    // để tránh rò rỉ Heap hoặc unmap nhầm MappedFile khi đọc qua tham chiếu non-const từ nhiều luồng.
    void ensureOwned() {
        if (owner_) {
            if (size_ > 0 && ptr_) {
                vec_.assign(ptr_, ptr_ + size_);
            } else {
                vec_.clear();
            }
            owner_.reset();
            syncFromVec();
        }
    }

    inline T& mut(size_t i) {
        if (mut_ptr_) return mut_ptr_[i];
        ensureOwned();
        return vec_[i];
    }

    inline T* mutData() {
        if (mut_ptr_) return mut_ptr_;
        ensureOwned();
        return vec_.data();
    }

    inline iterator mutBegin() {
        if (mut_ptr_) return mut_ptr_;
        ensureOwned();
        return vec_.data();
    }

    inline iterator mutEnd() {
        if (mut_ptr_) return mut_ptr_ + size_;
        ensureOwned();
        return vec_.data() + vec_.size();
    }

    void clear() noexcept {
        owner_.reset();
        vec_.clear();
        ptr_ = nullptr;
        mut_ptr_ = nullptr;
        size_ = 0;
    }

    void shrink_to_fit() {
        if (!owner_) {
            vec_.shrink_to_fit();
            syncFromVec();
        }
    }

    void reserve(size_t cap) {
        ensureOwned();
        vec_.reserve(cap);
        syncFromVec();
    }

    void resize(size_t count) {
        ensureOwned();
        vec_.resize(count);
        syncFromVec();
    }

    void resize(size_t count, const T& value) {
        ensureOwned();
        vec_.resize(count, value);
        syncFromVec();
    }

    void assign(size_t count, const T& value) {
        owner_.reset();
        vec_.assign(count, value);
        syncFromVec();
    }

    template <typename InputIt, typename = typename std::enable_if<!std::is_integral<InputIt>::value>::type>
    void assign(InputIt first, InputIt last) {
        owner_.reset();
        vec_.assign(first, last);
        syncFromVec();
    }

    void push_back(const T& value) {
        ensureOwned();
        vec_.push_back(value);
        syncFromVec();
    }

    void push_back(T&& value) {
        ensureOwned();
        vec_.push_back(std::move(value));
        syncFromVec();
    }

    template <typename... Args>
    T& emplace_back(Args&&... args) {
        ensureOwned();
        vec_.emplace_back(std::forward<Args>(args)...);
        syncFromVec();
        return vec_.back();
    }

    template <typename InputIt>
    iterator insert(const_iterator pos, InputIt first, InputIt last) {
        size_t idx = (ptr_ && pos >= ptr_) ? static_cast<size_t>(pos - ptr_) : size_;
        ensureOwned();
        auto it = vec_.insert(vec_.begin() + idx, first, last);
        syncFromVec();
        return vec_.data() + (it - vec_.begin());
    }

    iterator erase(const_iterator first, const_iterator last) {
        size_t i0 = (ptr_ && first >= ptr_) ? static_cast<size_t>(first - ptr_) : 0;
        size_t i1 = (ptr_ && last >= ptr_) ? static_cast<size_t>(last - ptr_) : 0;
        ensureOwned();
        auto it = vec_.erase(vec_.begin() + i0, vec_.begin() + i1);
        syncFromVec();
        return vec_.data() + (it - vec_.begin());
    }

    void swap(VecOrSpan& other) noexcept {
        if (this == &other) return;
        VecOrSpan tmp(std::move(*this));
        *this = std::move(other);
        other = std::move(tmp);
    }

private:
    inline void syncFromVec() noexcept {
        size_ = vec_.size();
        ptr_ = (size_ > 0) ? vec_.data() : nullptr;
        mut_ptr_ = (size_ > 0) ? vec_.data() : nullptr;
    }

    const T* ptr_ = nullptr;
    T* mut_ptr_ = nullptr;
    size_t size_ = 0;
    std::shared_ptr<const void> owner_;
    std::vector<T> vec_;
};

template <typename T>
inline bool operator==(const VecOrSpan<T>& a, const VecOrSpan<T>& b) {
    if (a.size() != b.size()) return false;
    if (a.data() == b.data()) return true;
    return std::equal(a.begin(), a.end(), b.begin());
}

template <typename T>
inline bool operator!=(const VecOrSpan<T>& a, const VecOrSpan<T>& b) {
    return !(a == b);
}

template <typename T>
inline bool operator==(const VecOrSpan<T>& a, const std::vector<T>& b) {
    if (a.size() != b.size()) return false;
    return std::equal(a.begin(), a.end(), b.begin());
}

template <typename T>
inline bool operator!=(const VecOrSpan<T>& a, const std::vector<T>& b) {
    return !(a == b);
}

template <typename T>
inline bool operator==(const std::vector<T>& a, const VecOrSpan<T>& b) {
    return b == a;
}

template <typename T>
inline bool operator!=(const std::vector<T>& a, const VecOrSpan<T>& b) {
    return !(b == a);
}
