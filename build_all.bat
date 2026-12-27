@echo off
chcp 65001 >nul 2>&1
setlocal

echo ============================================
echo   学习通实习打卡助手 — 构建脚本
echo ============================================
echo.

where pyinstaller >nul 2>&1
if errorlevel 1 (
    echo [错误] 未找到 pyinstaller。请先执行:
    echo        pip install pyinstaller
    exit /b 1
)

echo [1/2] 构建 后台打卡.exe ...
pyinstaller build\silent.spec --distpath dist --workpath build\work
if errorlevel 1 (
    echo [失败] 后台打卡.exe 构建出错，详见上方日志。
    exit /b 1
)
echo        完成 → dist\后台打卡.exe
echo.

echo [2/2] 构建 打卡助手.exe ...
pyinstaller build\gui.spec --distpath dist --workpath build\work
if errorlevel 1 (
    echo [失败] 打卡助手.exe 构建出错，详见上方日志。
    exit /b 1
)
echo        完成 → dist\打卡助手.exe
echo.

echo [配置] 初始化 dist\config\（不含任何真实凭据）...
if not exist dist\config mkdir dist\config
copy /y config\config.example.json dist\config\ >nul
if exist dist\config\config.json (
    echo        dist\config\config.json 已存在，保留不覆盖
) else (
    rem 生成"全空字段"的默认配置：GUI 可直接填写；后台 exe 会提示"配置缺失"而不会误用占位文字去登录
    python -c "import json,sys;sys.path.insert(0,'.');from core.config import DEFAULT_CONFIG;json.dump(DEFAULT_CONFIG,open(r'dist\config\config.json','w',encoding='utf-8'),ensure_ascii=False,indent=2)"
    if errorlevel 1 (
        echo        [警告] 默认配置生成失败，请手动复制 config\config.example.json 为 dist\config\config.json 并清空各字段
    ) else (
        echo        已生成 dist\config\config.json（字段为空，secret_store=dpapi；DPAPI 不可用时 GUI 保存会询问是否切换 keyfile）
    )
)

echo.

echo ============================================
echo   构建完成！发布包内容（dist\ 目录）：
echo ============================================
dir /b dist\
echo.
echo 将 dist\ 整个文件夹复制给用户即可。
pause
