"use strict";
// Interface text. {name} is filled in by the page.
globalThis.FileDirectoryStrings = (() => {
  const en = {
    title: "File Directory",
    up: "Parent folder", home: "Home folder", refresh: "Refresh", editPath: "Type a path",
    pathLabel: "Path", pathHint: "/path, ~/path or a relative path", go: "Go", breadcrumbs: "Current folder",
    filter: "Filter this folder", clearFilter: "Clear filter",
    foldersFirst: "Folders first", showHidden: "Show hidden files",
    name: "Name", size: "Size", modified: "Modified", sortDescending: "Sort Z to A", sortAscending: "Sort A to Z",
    entries: "Files and folders", openFolder: "Open folder",
    folder: "Folder", file: "File", other: "Special file", broken: "Broken link", unknown: "Unreadable", link: "link",
    loading: "Reading…", empty: "This folder is empty", noMatches: "Nothing matches the filter",
    count: "{n} items", concealed: "{n} hidden", truncated: "only the first 100,000 entries were read",
    previousPage: "Previous page", nextPage: "Next page", pageRange: "{from}–{to} of {total}",
    currentFolder: "Current folder", selected: "Selected", selectedCount: "{n} selected", clearSelection: "Clear selection",
    copyPath: "Copy path", copyArgument: "Copy as terminal argument",
    copiedPath: "Path copied", copiedPaths: "{n} paths copied, one per line",
    copiedArgument: "Copied as a terminal argument", copiedArguments: "{n} terminal arguments copied",
    copiedControl: "Path copied. It contains control characters: use “Copy as terminal argument” to paste it into a terminal.",
    copyFailed: "Not copied: {reason}",
    retry: "Try again", cannotOpen: "Cannot open this folder",
    err_denied: "no permission to read it", err_missing: "it does not exist", err_not_folder: "it is not a folder",
    err_invalid: "the path is not valid", err_busy: "other folders are still being read; try again shortly",
    err_too_long: "the result is over 64 KiB; select fewer items",
    err_not_text: "the name is not valid UTF-8; use “Copy as terminal argument”",
    err_line_break: "a name contains a line break; use “Copy as terminal argument”",
    err_timeout: "no response; the folder may be on a disconnected mount", err_stopped: "the plugin is not running yet",
    err_start: "The page could not connect to the workbench: {reason}",
  };

  const zhCN = {
    title: "文件目录",
    up: "上级目录", home: "家目录", refresh: "刷新", editPath: "输入路径",
    pathLabel: "路径", pathHint: "/路径、~/路径或相对路径", go: "前往", breadcrumbs: "当前目录",
    filter: "过滤当前目录", clearFilter: "清除过滤",
    foldersFirst: "文件夹优先", showHidden: "显示隐藏文件",
    name: "名称", size: "大小", modified: "修改时间", sortDescending: "按名称倒序", sortAscending: "按名称正序",
    entries: "文件和文件夹", openFolder: "打开文件夹",
    folder: "文件夹", file: "文件", other: "特殊文件", broken: "失效的链接", unknown: "无法读取", link: "链接",
    loading: "正在读取…", empty: "空目录", noMatches: "没有匹配的项目",
    count: "{n} 项", concealed: "另有 {n} 项隐藏", truncated: "只读取了前 100,000 项",
    previousPage: "上一页", nextPage: "下一页", pageRange: "{from}–{to} / {total}",
    currentFolder: "当前目录", selected: "已选", selectedCount: "已选 {n} 项", clearSelection: "取消选择",
    copyPath: "复制路径", copyArgument: "复制为终端参数",
    copiedPath: "已复制路径", copiedPaths: "已复制 {n} 个路径，每行一个",
    copiedArgument: "已复制为终端参数", copiedArguments: "已复制 {n} 个终端参数",
    copiedControl: "已复制路径。其中含有控制字符，粘贴到终端请改用“复制为终端参数”。",
    copyFailed: "未复制：{reason}",
    retry: "重试", cannotOpen: "无法打开此目录",
    err_denied: "没有读取权限", err_missing: "路径不存在", err_not_folder: "不是文件夹",
    err_invalid: "路径无效", err_busy: "其他目录仍在读取，请稍后重试",
    err_too_long: "内容超过 64 KiB，请减少选中项",
    err_not_text: "名称不是有效的 UTF-8，请改用“复制为终端参数”",
    err_line_break: "有名称包含换行，请改用“复制为终端参数”",
    err_timeout: "没有响应，目录可能位于已断开的挂载点", err_stopped: "插件尚未运行",
    err_start: "页面无法连接工作台：{reason}",
  };

  const zhTW = {
    title: "檔案目錄",
    up: "上層目錄", home: "家目錄", refresh: "重新整理", editPath: "輸入路徑",
    pathLabel: "路徑", pathHint: "/路徑、~/路徑或相對路徑", go: "前往", breadcrumbs: "目前目錄",
    filter: "篩選目前目錄", clearFilter: "清除篩選",
    foldersFirst: "資料夾優先", showHidden: "顯示隱藏檔案",
    name: "名稱", size: "大小", modified: "修改時間", sortDescending: "依名稱倒序", sortAscending: "依名稱正序",
    entries: "檔案和資料夾", openFolder: "開啟資料夾",
    folder: "資料夾", file: "檔案", other: "特殊檔案", broken: "失效的連結", unknown: "無法讀取", link: "連結",
    loading: "正在讀取…", empty: "空目錄", noMatches: "沒有符合的項目",
    count: "{n} 項", concealed: "另有 {n} 項隱藏", truncated: "只讀取了前 100,000 項",
    previousPage: "上一頁", nextPage: "下一頁", pageRange: "{from}–{to} / {total}",
    currentFolder: "目前目錄", selected: "已選", selectedCount: "已選 {n} 項", clearSelection: "取消選取",
    copyPath: "複製路徑", copyArgument: "複製為終端參數",
    copiedPath: "已複製路徑", copiedPaths: "已複製 {n} 個路徑，每行一個",
    copiedArgument: "已複製為終端參數", copiedArguments: "已複製 {n} 個終端參數",
    copiedControl: "已複製路徑。其中含有控制字元，貼到終端請改用「複製為終端參數」。",
    copyFailed: "未複製：{reason}",
    retry: "重試", cannotOpen: "無法開啟此目錄",
    err_denied: "沒有讀取權限", err_missing: "路徑不存在", err_not_folder: "不是資料夾",
    err_invalid: "路徑無效", err_busy: "其他目錄仍在讀取，請稍後重試",
    err_too_long: "內容超過 64 KiB，請減少選取項目",
    err_not_text: "名稱不是有效的 UTF-8，請改用「複製為終端參數」",
    err_line_break: "有名稱包含換行，請改用「複製為終端參數」",
    err_timeout: "沒有回應，目錄可能位於已中斷的掛載點", err_stopped: "外掛尚未執行",
    err_start: "頁面無法連線至工作台：{reason}",
  };

  function pick(locale) {
    const tag = String(locale || "");
    if (/^zh[-_](tw|hk|mo|hant)/i.test(tag)) return { tag: "zh-TW", strings: zhTW };
    if (/^zh/i.test(tag)) return { tag: "zh-CN", strings: zhCN };
    return { tag: "en", strings: en };
  }

  return { all: { en, "zh-CN": zhCN, "zh-TW": zhTW }, pick };
})();
