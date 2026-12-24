// "Convert with ImgConverter" in the first level of the Windows 11 right-click
// menu. Explorer loads this IExplorerCommand through the sparse package that
// build_shellmenu.py makes. The commands it runs come from shellmenu.cfg next to
// this DLL, which `ImgConverter --register-shell` writes:
//
//   Title=Convert with ImgConverter
//   Icon=C:\path\ImgConverter.exe,0
//   Files="C:\path\ImgConverter.exe" --show-errors --files
//   Folder="C:\path\ImgConverter.exe" --show-errors --input
//
// Selected files are appended to Files (several runs when the command line
// would get too long); each selected folder gets its own Folder run.

#include <windows.h>
#include <shobjidl_core.h>
#include <shlwapi.h>

#include <new>
#include <string>
#include <vector>

// {7A3E5C1D-2B4F-4E8A-9C61-3F0D2B7E9A15}
static const CLSID CLSID_ImgConverterMenu = {
    0x7a3e5c1d, 0x2b4f, 0x4e8a, {0x9c, 0x61, 0x3f, 0x0d, 0x2b, 0x7e, 0x9a, 0x15}};

static HMODULE g_module = nullptr;
static long g_objects = 0;
static long g_locks = 0;
static const size_t kMaxCommandLine = 30000;  // CreateProcess allows 32767

static std::wstring ModuleDir() {
    std::wstring path(32768, L'\0');
    DWORD n = GetModuleFileNameW(g_module, path.data(), static_cast<DWORD>(path.size()));
    path.resize(n);
    size_t slash = path.find_last_of(L"\\/");
    return slash == std::wstring::npos ? std::wstring(L".") : path.substr(0, slash);
}

static std::wstring ConfigValue(const wchar_t* key) {
    std::wstring file = ModuleDir() + L"\\shellmenu.cfg";
    HANDLE h = CreateFileW(file.c_str(), GENERIC_READ, FILE_SHARE_READ | FILE_SHARE_DELETE, nullptr,
                           OPEN_EXISTING, FILE_ATTRIBUTE_NORMAL, nullptr);
    if (h == INVALID_HANDLE_VALUE) return L"";
    std::string bytes;
    char buffer[4096];
    DWORD got = 0;
    while (bytes.size() < (1u << 20) && ReadFile(h, buffer, sizeof buffer, &got, nullptr) && got) {
        bytes.append(buffer, got);
    }
    CloseHandle(h);
    int wide = MultiByteToWideChar(CP_UTF8, 0, bytes.data(), static_cast<int>(bytes.size()), nullptr, 0);
    std::wstring text(wide, L'\0');
    MultiByteToWideChar(CP_UTF8, 0, bytes.data(), static_cast<int>(bytes.size()), text.data(), wide);
    if (!text.empty() && text[0] == 0xFEFF) text.erase(0, 1);
    std::wstring prefix = std::wstring(key) + L"=";
    size_t pos = 0;
    while (pos < text.size()) {
        size_t end = text.find(L'\n', pos);
        if (end == std::wstring::npos) end = text.size();
        std::wstring line = text.substr(pos, end - pos);
        if (!line.empty() && line.back() == L'\r') line.pop_back();
        if (line.compare(0, prefix.size(), prefix) == 0) return line.substr(prefix.size());
        pos = end + 1;
    }
    return L"";
}

// Quote one argument the way CommandLineToArgvW and the C runtime read it back.
static void AppendQuoted(std::wstring& command, const std::wstring& arg) {
    command += L" \"";
    size_t backslashes = 0;
    for (wchar_t c : arg) {
        if (c == L'\\') {
            ++backslashes;
            continue;
        }
        if (c == L'"') {
            command.append(backslashes * 2 + 1, L'\\');
        } else {
            command.append(backslashes, L'\\');
        }
        command += c;
        backslashes = 0;
    }
    command.append(backslashes * 2, L'\\');
    command += L'"';
}

static bool Launch(std::wstring command, DWORD& error) {
    STARTUPINFOW startup = {};
    startup.cb = sizeof startup;
    PROCESS_INFORMATION process = {};
    // No console window when the app runs from source through python.exe.
    if (!CreateProcessW(nullptr, command.data(), nullptr, nullptr, FALSE, CREATE_NO_WINDOW, nullptr,
                        nullptr, &startup, &process)) {
        if (!error) error = GetLastError();
        return false;
    }
    CloseHandle(process.hThread);
    CloseHandle(process.hProcess);
    return true;
}

class Command final : public IExplorerCommand {
public:
    Command() { InterlockedIncrement(&g_objects); }

    IFACEMETHODIMP QueryInterface(REFIID riid, void** out) override {
        if (!out) return E_POINTER;
        if (riid == IID_IUnknown || riid == __uuidof(IExplorerCommand)) {
            *out = static_cast<IExplorerCommand*>(this);
            AddRef();
            return S_OK;
        }
        *out = nullptr;
        return E_NOINTERFACE;
    }
    IFACEMETHODIMP_(ULONG) AddRef() override { return InterlockedIncrement(&refs_); }
    IFACEMETHODIMP_(ULONG) Release() override {
        long left = InterlockedDecrement(&refs_);
        if (!left) delete this;
        return left;
    }

    IFACEMETHODIMP GetTitle(IShellItemArray*, LPWSTR* name) override {
        std::wstring title = ConfigValue(L"Title");
        return SHStrDupW(title.empty() ? L"Convert with ImgConverter" : title.c_str(), name);
    }
    IFACEMETHODIMP GetIcon(IShellItemArray*, LPWSTR* icon) override {
        std::wstring value = ConfigValue(L"Icon");
        if (value.empty()) {
            *icon = nullptr;
            return E_NOTIMPL;
        }
        return SHStrDupW(value.c_str(), icon);
    }
    IFACEMETHODIMP GetToolTip(IShellItemArray*, LPWSTR* tip) override {
        *tip = nullptr;
        return E_NOTIMPL;
    }
    IFACEMETHODIMP GetCanonicalName(GUID* guid) override {
        *guid = CLSID_ImgConverterMenu;
        return S_OK;
    }
    IFACEMETHODIMP GetState(IShellItemArray*, BOOL, EXPCMDSTATE* state) override {
        *state = ECS_ENABLED;
        return S_OK;
    }
    IFACEMETHODIMP GetFlags(EXPCMDFLAGS* flags) override {
        *flags = ECF_DEFAULT;
        return S_OK;
    }
    IFACEMETHODIMP EnumSubCommands(IEnumExplorerCommand** commands) override {
        *commands = nullptr;
        return E_NOTIMPL;
    }

    IFACEMETHODIMP Invoke(IShellItemArray* items, IBindCtx*) override {
        if (!items) return E_INVALIDARG;
        DWORD count = 0;
        HRESULT hr = items->GetCount(&count);
        if (FAILED(hr)) return hr;
        std::vector<std::wstring> files, folders;
        for (DWORD i = 0; i < count; ++i) {
            IShellItem* item = nullptr;
            if (FAILED(items->GetItemAt(i, &item))) continue;
            PWSTR path = nullptr;
            if (SUCCEEDED(item->GetDisplayName(SIGDN_FILESYSPATH, &path))) {
                DWORD attributes = GetFileAttributesW(path);
                bool folder = attributes != INVALID_FILE_ATTRIBUTES && (attributes & FILE_ATTRIBUTE_DIRECTORY);
                (folder ? folders : files).push_back(path);
                CoTaskMemFree(path);
            }
            item->Release();
        }
        std::wstring files_command = ConfigValue(L"Files");
        std::wstring folder_command = ConfigValue(L"Folder");
        if ((!files.empty() && files_command.empty()) || (!folders.empty() && folder_command.empty())) {
            return HRESULT_FROM_WIN32(ERROR_FILE_NOT_FOUND);  // no shellmenu.cfg
        }
        DWORD error = 0;
        if (!files.empty()) {
            std::wstring command = files_command;
            size_t added = 0;
            for (const std::wstring& file : files) {
                std::wstring longer = command;
                AppendQuoted(longer, file);
                if (longer.size() > kMaxCommandLine && added) {
                    Launch(command, error);
                    command = files_command;
                    AppendQuoted(command, file);
                    added = 1;
                } else {
                    command.swap(longer);
                    ++added;
                }
            }
            Launch(command, error);
        }
        for (const std::wstring& folder : folders) {
            std::wstring command = folder_command;
            AppendQuoted(command, folder);
            Launch(command, error);
        }
        return error ? HRESULT_FROM_WIN32(error) : S_OK;
    }

private:
    ~Command() { InterlockedDecrement(&g_objects); }
    long refs_ = 1;
};

class Factory final : public IClassFactory {
public:
    IFACEMETHODIMP QueryInterface(REFIID riid, void** out) override {
        if (!out) return E_POINTER;
        if (riid == IID_IUnknown || riid == IID_IClassFactory) {
            *out = static_cast<IClassFactory*>(this);
            return S_OK;
        }
        *out = nullptr;
        return E_NOINTERFACE;
    }
    IFACEMETHODIMP_(ULONG) AddRef() override { return 2; }  // static object
    IFACEMETHODIMP_(ULONG) Release() override { return 1; }
    IFACEMETHODIMP CreateInstance(IUnknown* outer, REFIID riid, void** out) override {
        if (!out) return E_POINTER;
        *out = nullptr;
        if (outer) return CLASS_E_NOAGGREGATION;
        Command* command = new (std::nothrow) Command();
        if (!command) return E_OUTOFMEMORY;
        HRESULT hr = command->QueryInterface(riid, out);
        command->Release();
        return hr;
    }
    IFACEMETHODIMP LockServer(BOOL lock) override {
        if (lock) {
            InterlockedIncrement(&g_locks);
        } else {
            InterlockedDecrement(&g_locks);
        }
        return S_OK;
    }
};

static Factory g_factory;

STDAPI DllGetClassObject(REFCLSID clsid, REFIID riid, LPVOID* out) {
    if (!out) return E_POINTER;
    *out = nullptr;
    if (clsid != CLSID_ImgConverterMenu) return CLASS_E_CLASSNOTAVAILABLE;
    return g_factory.QueryInterface(riid, out);
}

STDAPI DllCanUnloadNow() { return g_objects == 0 && g_locks == 0 ? S_OK : S_FALSE; }

BOOL APIENTRY DllMain(HMODULE module, DWORD reason, LPVOID) {
    if (reason == DLL_PROCESS_ATTACH) {
        g_module = module;
        DisableThreadLibraryCalls(module);
    }
    return TRUE;
}
