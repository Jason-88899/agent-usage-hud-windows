# Agent Usage HUD for Windows

A Windows 11 taskbar widget for checking Codex quotas, Antigravity token usage, and DeepSeek Harness usage and balance at a glance.

| Agent | What you can see |
| --- | --- |
| ChatGPT / Codex | Remaining account quota by window, local token totals, and recent sessions |
| Antigravity | Local usage by model family and quotas when the Antigravity service exposes them |
| DeepSeek Harness | Local token totals and account balance when available |

The HUD does not send prompts or make inference requests. It reads local agent data and may query account quota or balance. Available metrics depend on the installed clients and signed-in accounts.

## Quick start

1. Install Python 3.11 or later on Windows 11. Download and extract the repository with **Code �� Download ZIP**, then open PowerShell in the extracted folder.
2. Create a virtual environment and install the dependencies.

   ```powershell
   py -3 -m venv .venv
   .\.venv\Scripts\python.exe -m pip install -r requirements.txt
   ```

3. Double-click `start_hud.vbs`. Hover over an agent icon for details. Right-click the HUD or tray icon for **Refresh Now**, **Settings**, or **Quit**.

## �����÷�

����һ�����ڲ鿴 Codex��Antigravity �� DeepSeek Harness ������ Windows 11 ������С��������ؽ�ѹ������ĿĿ¼������������������˫�� `start_hud.vbs`����ͣ�鿴���飬�Ҽ���ˢ�»�������á�Codex �������ٷֱȱ�ʾ **5 Сʱ���ڵ�ʣ�����**��ʵʱ��ѯ������ʱ��HUD ����������Ч�Ľ��ڻỰ���ա�

## Credits

The bot animation is adapted from [Agent HUD](https://github.com/jazzenchen/agent-hud-open) under the Apache License 2.0. Provider icons are distributed with their [third-party notices](agent_hud/assets/NOTICE.txt).
