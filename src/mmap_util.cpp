#include "mmap_util.h"

#include <atomic>
#include <cctype>
#include <cerrno>
#include <cstdlib>
#include <cstring>

#ifdef _WIN32
  #ifndef NOMINMAX
    #define NOMINMAX
  #endif
  #include <windows.h>
#else
  #include <fcntl.h>
  #include <sys/mman.h>
  #include <sys/stat.h>
  #include <unistd.h>
#endif

namespace {

std::atomic<int> g_mmap_override{-1};
std::atomic<int> g_cold_evict_override{-1};

#ifdef _WIN32
struct Win32MemRangeEntry {
    void*  VirtualAddress;
    SIZE_T NumberOfBytes;
};
using PrefetchVirtualMemoryFn = BOOL(WINAPI*)(HANDLE, ULONG_PTR, Win32MemRangeEntry*, ULONG);

PrefetchVirtualMemoryFn getWin32PrefetchFn() noexcept {
    static PrefetchVirtualMemoryFn fn = []() -> PrefetchVirtualMemoryFn {
        HMODULE kernel32 = ::GetModuleHandleW(L"kernel32.dll");
        if (!kernel32) return nullptr;
        return reinterpret_cast<PrefetchVirtualMemoryFn>(
            ::GetProcAddress(kernel32, "PrefetchVirtualMemory"));
    }();
    return fn;
}

std::wstring utf8ToWide(const std::string& s) {
    if (s.empty()) return {};
    int needed = ::MultiByteToWideChar(CP_UTF8, 0, s.data(), static_cast<int>(s.size()), nullptr, 0);
    if (needed <= 0) {
        return std::wstring(s.begin(), s.end());
    }
    std::wstring out(static_cast<size_t>(needed), L'\0');
    ::MultiByteToWideChar(CP_UTF8, 0, s.data(), static_cast<int>(s.size()), &out[0], needed);
    return out;
}
#endif

inline bool clampPageRange(size_t total_size,
                           size_t offset,
                           size_t length,
                           size_t& out_aligned_off,
                           size_t& out_aligned_len) noexcept
{
    if (total_size == 0 || offset >= total_size) return false;
    size_t end_off = (length == 0 || offset + length > total_size || offset + length < offset)
        ? total_size
        : (offset + length);
    if (end_off <= offset) return false;
    out_aligned_off = offset & ~static_cast<size_t>(ROUTING_PAGE_ALIGN - 1);
    out_aligned_len = end_off - out_aligned_off;
    return out_aligned_len > 0;
}

} // namespace

void setRoutingMmapOverride(int mode) noexcept {
    g_mmap_override.store(mode, std::memory_order_relaxed);
}

bool isRoutingMmapEnabled() noexcept {
    int ov = g_mmap_override.load(std::memory_order_relaxed);
    if (ov == 0) return false;
    if (ov > 0) return true;

    const char* env = std::getenv("ROUTING_USE_MMAP");
    if (!env || env[0] == '\0') return true;
    std::string v(env);
    for (char& c : v) c = static_cast<char>(std::tolower(static_cast<unsigned char>(c)));
    if (v == "0" || v == "false" || v == "no" || v == "off") return false;
    return true;
}

void setRoutingColdEvictOverride(int mode) noexcept {
    g_cold_evict_override.store(mode, std::memory_order_relaxed);
}

bool isRoutingColdEvictEnabled() noexcept {
    int ov = g_cold_evict_override.load(std::memory_order_relaxed);
    if (ov == 0) return false;
    if (ov > 0) return true;

    const char* env = std::getenv("ROUTING_EVICT_COLD_PAGES");
    if (!env || env[0] == '\0') return false;
    std::string v(env);
    for (char& c : v) c = static_cast<char>(std::tolower(static_cast<unsigned char>(c)));
    return (v == "1" || v == "true" || v == "yes" || v == "on");
}

bool writeZeroPaddingTo4096(FILE* f, uint64_t current_offset, uint64_t& out_aligned_offset) {
    if (!f) return false;
    uint64_t aligned = alignUp4096(current_offset);
    uint64_t pad = aligned - current_offset;
    if (pad > 0) {
        static constexpr uint8_t ZEROS[256] = {0};
        uint64_t rem = pad;
        while (rem > 0) {
            size_t chunk = static_cast<size_t>(std::min<uint64_t>(rem, sizeof(ZEROS)));
            if (std::fwrite(ZEROS, 1, chunk, f) != chunk) return false;
            rem -= chunk;
        }
    }
    out_aligned_offset = aligned;
    return true;
}

MappedFile::~MappedFile() {
    close();
}

MappedFile::MappedFile(MappedFile&& other) noexcept
    : data_(other.data_),
      mut_data_(other.mut_data_),
      size_(other.size_),
      is_open_(other.is_open_),
      writable_(other.writable_),
      path_(std::move(other.path_))
#ifdef _WIN32
    , file_handle_(other.file_handle_),
      map_handle_(other.map_handle_)
#endif
{
    other.data_ = nullptr;
    other.mut_data_ = nullptr;
    other.size_ = 0;
    other.is_open_ = false;
    other.writable_ = false;
#ifdef _WIN32
    other.file_handle_ = nullptr;
    other.map_handle_ = nullptr;
#endif
}

MappedFile& MappedFile::operator=(MappedFile&& other) noexcept {
    if (this == &other) return *this;
    close();
    data_ = other.data_;
    mut_data_ = other.mut_data_;
    size_ = other.size_;
    is_open_ = other.is_open_;
    writable_ = other.writable_;
    path_ = std::move(other.path_);
    other.data_ = nullptr;
    other.mut_data_ = nullptr;
    other.size_ = 0;
    other.is_open_ = false;
    other.writable_ = false;
#ifdef _WIN32
    file_handle_ = other.file_handle_;
    map_handle_ = other.map_handle_;
    other.file_handle_ = nullptr;
    other.map_handle_ = nullptr;
#endif
    return *this;
}

std::shared_ptr<MappedFile> MappedFile::openReadOnly(const std::string& filepath,
                                                     std::string* out_error)
{
    auto fail = [&](const std::string& msg) -> std::shared_ptr<MappedFile> {
        if (out_error) *out_error = msg;
        return nullptr;
    };

#ifdef _WIN32
    std::wstring wpath = utf8ToWide(filepath);
    HANDLE hFile = ::CreateFileW(
        wpath.c_str(),
        GENERIC_READ,
        FILE_SHARE_READ | FILE_SHARE_WRITE | FILE_SHARE_DELETE,
        nullptr,
        OPEN_EXISTING,
        FILE_ATTRIBUTE_NORMAL,
        nullptr);
    if (hFile == INVALID_HANDLE_VALUE) {
        return fail("CreateFileW failed for: " + filepath);
    }

    LARGE_INTEGER li{};
    if (!::GetFileSizeEx(hFile, &li) || li.QuadPart < 0) {
        ::CloseHandle(hFile);
        return fail("GetFileSizeEx failed for: " + filepath);
    }

    auto mf = std::make_shared<MappedFile>();
    mf->path_ = filepath;
    mf->size_ = static_cast<size_t>(li.QuadPart);
    if (mf->size_ == 0) {
        ::CloseHandle(hFile);
        mf->is_open_ = true;
        if (out_error) out_error->clear();
        return mf;
    }

    HANDLE hMap = ::CreateFileMappingW(hFile, nullptr, PAGE_READONLY, 0, 0, nullptr);
    if (!hMap) {
        ::CloseHandle(hFile);
        return fail("CreateFileMappingW failed for: " + filepath);
    }

    const void* view = ::MapViewOfFile(hMap, FILE_MAP_READ, 0, 0, 0);
    if (!view) {
        ::CloseHandle(hMap);
        ::CloseHandle(hFile);
        return fail("MapViewOfFile failed for: " + filepath);
    }

    mf->file_handle_ = hFile;
    mf->map_handle_ = hMap;
    mf->data_ = static_cast<const uint8_t*>(view);
    mf->is_open_ = true;
    if (out_error) out_error->clear();
    return mf;
#else
    int fd = ::open(filepath.c_str(), O_RDONLY);
    if (fd < 0) {
        return fail("open(O_RDONLY) failed for: " + filepath);
    }

    struct stat st{};
    if (::fstat(fd, &st) != 0 || st.st_size < 0) {
        ::close(fd);
        return fail("fstat failed for: " + filepath);
    }

    auto mf = std::make_shared<MappedFile>();
    mf->path_ = filepath;
    mf->size_ = static_cast<size_t>(st.st_size);
    if (mf->size_ == 0) {
        ::close(fd);
        mf->is_open_ = true;
        if (out_error) out_error->clear();
        return mf;
    }

    void* ptr = ::mmap(nullptr, mf->size_, PROT_READ, MAP_SHARED, fd, 0);
    ::close(fd); // POSIX cho phép đóng fd ngay sau khi mmap thành công
    if (ptr == MAP_FAILED) {
        return fail("mmap(PROT_READ, MAP_SHARED) failed for: " + filepath);
    }

    mf->data_ = static_cast<const uint8_t*>(ptr);
    mf->is_open_ = true;
    if (out_error) out_error->clear();
    return mf;
#endif
}

std::shared_ptr<MappedFile> MappedFile::createReadWrite(const std::string& filepath,
                                                        size_t byte_size,
                                                        std::string* out_error)
{
    auto fail = [&](const std::string& msg) -> std::shared_ptr<MappedFile> {
        if (out_error) *out_error = msg;
        return nullptr;
    };

#ifdef _WIN32
    std::wstring wpath = utf8ToWide(filepath);
    HANDLE hFile = ::CreateFileW(
        wpath.c_str(),
        GENERIC_READ | GENERIC_WRITE,
        FILE_SHARE_READ | FILE_SHARE_WRITE | FILE_SHARE_DELETE,
        nullptr,
        CREATE_ALWAYS,
        FILE_ATTRIBUTE_NORMAL,
        nullptr);
    if (hFile == INVALID_HANDLE_VALUE) {
        return fail("CreateFileW(RW) failed for: " + filepath);
    }

    auto mf = std::make_shared<MappedFile>();
    mf->path_ = filepath;
    mf->size_ = byte_size;
    mf->writable_ = true;
    if (byte_size == 0) {
        ::CloseHandle(hFile);
        mf->is_open_ = true;
        if (out_error) out_error->clear();
        return mf;
    }

    LARGE_INTEGER li{};
    li.QuadPart = static_cast<LONGLONG>(byte_size);
    if (!::SetFilePointerEx(hFile, li, nullptr, FILE_BEGIN) || !::SetEndOfFile(hFile)) {
        ::CloseHandle(hFile);
        ::DeleteFileW(wpath.c_str());
        return fail("SetFilePointerEx/SetEndOfFile failed for: " + filepath);
    }

    const uint64_t u64_sz = static_cast<uint64_t>(byte_size);
    DWORD sz_high = static_cast<DWORD>((u64_sz >> 32) & 0xFFFFFFFFULL);
    DWORD sz_low = static_cast<DWORD>(u64_sz & 0xFFFFFFFFULL);
    HANDLE hMap = ::CreateFileMappingW(hFile, nullptr, PAGE_READWRITE, sz_high, sz_low, nullptr);
    if (!hMap) {
        ::CloseHandle(hFile);
        ::DeleteFileW(wpath.c_str());
        return fail("CreateFileMappingW(PAGE_READWRITE) failed for: " + filepath);
    }

    void* view = ::MapViewOfFile(hMap, FILE_MAP_ALL_ACCESS, 0, 0, byte_size);
    if (!view) {
        ::CloseHandle(hMap);
        ::CloseHandle(hFile);
        ::DeleteFileW(wpath.c_str());
        return fail("MapViewOfFile(FILE_MAP_ALL_ACCESS) failed for: " + filepath);
    }

    mf->file_handle_ = hFile;
    mf->map_handle_ = hMap;
    mf->mut_data_ = static_cast<uint8_t*>(view);
    mf->data_ = mf->mut_data_;
    mf->is_open_ = true;
    if (out_error) out_error->clear();
    return mf;
#else
    int fd = ::open(filepath.c_str(), O_RDWR | O_CREAT | O_TRUNC, 0644);
    if (fd < 0) {
        return fail("open(O_RDWR|O_CREAT|O_TRUNC) failed for: " + filepath + " (" + std::strerror(errno) + ")");
    }

    auto mf = std::make_shared<MappedFile>();
    mf->path_ = filepath;
    mf->size_ = byte_size;
    mf->writable_ = true;
    if (byte_size == 0) {
        ::close(fd);
        mf->is_open_ = true;
        if (out_error) out_error->clear();
        return mf;
    }

    // Giu cho vat ly truoc khi mmap(PROT_WRITE) de bat ENOSPC sach se va tranh SIGBUS tren tmpfs.
    int fa_rc = ::posix_fallocate(fd, 0, static_cast<off_t>(byte_size));
    if (fa_rc != 0) {
        ::close(fd);
        ::unlink(filepath.c_str());
        return fail("posix_fallocate failed for: " + filepath + " (" + std::strerror(fa_rc) + ")");
    }

    void* ptr = ::mmap(nullptr, byte_size, PROT_READ | PROT_WRITE, MAP_SHARED, fd, 0);
    int mmap_err = errno;
    ::close(fd);
    if (ptr == MAP_FAILED) {
        ::unlink(filepath.c_str());
        return fail("mmap(PROT_READ|PROT_WRITE, MAP_SHARED) failed for: " + filepath + " (" + std::strerror(mmap_err) + ")");
    }

  #ifdef MADV_HUGEPAGE
    (void)::madvise(ptr, byte_size, MADV_HUGEPAGE);
  #endif

    mf->mut_data_ = static_cast<uint8_t*>(ptr);
    mf->data_ = mf->mut_data_;
    mf->is_open_ = true;
    if (out_error) out_error->clear();
    return mf;
#endif
}

void MappedFile::close() noexcept {
#ifdef _WIN32
    if (data_) {
        ::UnmapViewOfFile(data_);
        data_ = nullptr;
    }
    mut_data_ = nullptr;
    if (map_handle_) {
        ::CloseHandle(static_cast<HANDLE>(map_handle_));
        map_handle_ = nullptr;
    }
    if (file_handle_) {
        ::CloseHandle(static_cast<HANDLE>(file_handle_));
        file_handle_ = nullptr;
    }
#else
    if (data_ && size_ > 0) {
        ::munmap(const_cast<uint8_t*>(data_), size_);
    }
    data_ = nullptr;
    mut_data_ = nullptr;
#endif
    size_ = 0;
    is_open_ = false;
    writable_ = false;
}

void MappedFile::adviseWillNeed(size_t offset, size_t length) const noexcept {
    if (!data_ || size_ == 0) return;
    size_t a_off = 0, a_len = 0;
    if (!clampPageRange(size_, offset, length, a_off, a_len)) return;
#ifdef _WIN32
    if (auto fn = getWin32PrefetchFn()) {
        Win32MemRangeEntry entry{};
        entry.VirtualAddress = const_cast<uint8_t*>(data_ + a_off);
        entry.NumberOfBytes = a_len;
        (void)fn(::GetCurrentProcess(), 1, &entry, 0);
    }
#else
    (void)::posix_madvise(const_cast<uint8_t*>(data_ + a_off), a_len, POSIX_MADV_WILLNEED);
#endif
}

void MappedFile::adviseSequential(size_t offset, size_t length) const noexcept {
    if (!data_ || size_ == 0) return;
    size_t a_off = 0, a_len = 0;
    if (!clampPageRange(size_, offset, length, a_off, a_len)) return;
#ifndef _WIN32
    (void)::posix_madvise(const_cast<uint8_t*>(data_ + a_off), a_len, POSIX_MADV_SEQUENTIAL);
#endif
}

void MappedFile::adviseDontNeed(size_t offset, size_t length) const noexcept {
    if (!data_ || size_ == 0) return;
    size_t a_off = 0, a_len = 0;
    if (!clampPageRange(size_, offset, length, a_off, a_len)) return;
#ifdef _WIN32
    // Trên Windows, VirtualUnlock giải phóng ghim working set an toàn cho file-backed read-only view.
    (void)::VirtualUnlock(const_cast<uint8_t*>(data_ + a_off), a_len);
#else
  #ifdef MADV_DONTNEED
    // Trên vùng file-backed PROT_READ MAP_SHARED, MADV_DONTNEED xả ngay trang sạch khỏi RSS,
    // lần đọc tiếp theo sẽ nạp lại đúng byte gốc từ đĩa qua Page Fault.
    if (::madvise(const_cast<uint8_t*>(data_ + a_off), a_len, MADV_DONTNEED) != 0) {
        (void)::posix_madvise(const_cast<uint8_t*>(data_ + a_off), a_len, POSIX_MADV_DONTNEED);
    }
  #else
    (void)::posix_madvise(const_cast<uint8_t*>(data_ + a_off), a_len, POSIX_MADV_DONTNEED);
  #endif
#endif
}
