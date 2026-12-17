@echo off
echo ========================================
echo INSTALLING GEMINI DEPENDENCIES
echo ========================================
echo.

echo [1/4] Installing google-generativeai...
pip install google-generativeai>=0.8.0
if %errorlevel% neq 0 (
    echo ERROR: Failed to install google-generativeai
    pause
    exit /b 1
)

echo.
echo [2/4] Installing requests...
pip install requests>=2.31.0
if %errorlevel% neq 0 (
    echo ERROR: Failed to install requests
    pause
    exit /b 1
)

echo.
echo [3/4] Installing beautifulsoup4...
pip install beautifulsoup4>=4.12.0
if %errorlevel% neq 0 (
    echo ERROR: Failed to install beautifulsoup4
    pause
    exit /b 1
)

echo.
echo [4/4] Installing tenacity...
pip install tenacity>=8.2.0
if %errorlevel% neq 0 (
    echo ERROR: Failed to install tenacity
    pause
    exit /b 1
)

echo.
echo ========================================
echo VERIFYING INSTALLATION...
echo ========================================
echo.

python -c "import google.generativeai; print('✅ google-generativeai OK')"
if %errorlevel% neq 0 (
    echo ❌ google-generativeai NOT installed
    pause
    exit /b 1
)

python -c "import requests; print('✅ requests OK')"
python -c "import bs4; print('✅ beautifulsoup4 OK')"
python -c "import tenacity; print('✅ tenacity OK')"

echo.
echo ========================================
echo ✅ ALL DEPENDENCIES INSTALLED!
echo ========================================
echo.
echo You can now use AI Personalization feature.
echo Don't forget to add Gemini API key to config.json!
echo.
pause