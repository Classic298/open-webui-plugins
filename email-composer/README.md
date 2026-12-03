# ✉️ Email Composer

<img width="6400" height="1600" alt="banner-email-composer" src="https://github.com/user-attachments/assets/57ae4b98-b8f5-4d7f-8669-80e35f078348" />

AI-powered email drafting with an interactive Rich UI card embedded directly in chat.

> [!TIP]
> **🚀 [Jump to Setup Guide](#setup)** — get up and running in under 1 minute.

![Preview](assets/preview.png)

## Features

- Rich text editing with formatting toolbar (bold, italic, underline, headings, lists)
- To / CC / BCC address chips with keyboard shortcuts
- Priority badges (high / normal / low)
- Copy body as rich text
- Download as `.eml` file
- One-click send via `mailto:`
- Autosave (requires *iframe Sandbox Allow Same Origin*)
- Word and character count

## Components

| File | Type | Install location |
|------|------|-----------------|
| `tool.py` | Tool | Workspace → Tools |

## Setup

1. Copy the contents of `tool.py`
2. In Open WebUI, go to **Workspace → Tools → +** (**Create** on Open WebUI 0.13.5 and older)
3. Paste the code and click **Save**
4. In Open WebUI, go to **Settings → Models** and edit your model
5. Under **Tools**, enable the **Email Composer** tool (or enable it in the chat on demand)
6. Check the model's **Function Calling** is **not** set to `Legacy` (Advanced Params). `Default` and `Native` both work, and `Default` has been native since Open WebUI `0.10.0`
7. Save

### Optional

- Enable **iframe Sandbox Allow Same Origin** in **Settings → Preferences** (**Settings → Interface** on Open WebUI 0.13.5 and older) **(for autosave and for matching the Open WebUI theme - all other features work without it)**

## Usage

Ask your model to compose, write, or draft an email. The tool renders an interactive card where you can edit all fields, then copy, download, or send.
