import yt_dlp
import os
import sys
import re
import threading
import subprocess
import shutil
import tkinter as tk
from tkinter import filedialog, messagebox, ttk

# ---------------------------------------------------------------------------
# UTILITÁRIOS DE CAMINHO (compatível com PyInstaller)
# ---------------------------------------------------------------------------

def get_base_path():
    if getattr(sys, 'frozen', False):
        return sys._MEIPASS
    return os.path.dirname(os.path.abspath(__file__))


BASE_DIR = get_base_path()


def resource_path(relative_path: str) -> str:
    return os.path.join(BASE_DIR, relative_path)


# ---------------------------------------------------------------------------
# LIMPEZA DE ESCAPE ANSI
# ---------------------------------------------------------------------------

_ANSI_RE = re.compile(r'\x1b\[[0-9;]*m')


def strip_ansi(text: str) -> str:
    return _ANSI_RE.sub('', text)


# ---------------------------------------------------------------------------
# VERIFICAÇÃO DE DEPENDÊNCIAS
# ---------------------------------------------------------------------------

def check_deno() -> bool:
    """Retorna True se o Deno estiver disponível no PATH."""
    return shutil.which('deno') is not None


def check_ffmpeg() -> bool:
    """Retorna True se o ffmpeg estiver disponível no PATH."""
    return shutil.which('ffmpeg') is not None


def get_video_encoder_args() -> list[str]:
    """Escolhe um encoder H.264 de GPU disponível no FFmpeg.

    A presença do encoder no build não garante que o driver/dispositivo esteja
    utilizável; por isso a escolha é baseada no FFmpeg instalado, em ordem de
    preferência NVIDIA, AMD e Intel. Builds sem suporte a hardware usam x264.
    """
    try:
        result = subprocess.run(
            ['ffmpeg', '-hide_banner', '-encoders'],
            capture_output=True,
            text=True,
            timeout=10,
            check=False,
        )
        encoders = result.stdout + result.stderr
    except (OSError, subprocess.SubprocessError):
        encoders = ''

    available = {
        name for name in ('h264_nvenc', 'h264_amf', 'h264_qsv')
        if re.search(rf'\b{re.escape(name)}\b', encoders)
    }

    if 'h264_nvenc' in available:
        return ['-c:v', 'h264_nvenc', '-preset', 'p5', '-cq', '18', '-b:v', '0']
    if 'h264_amf' in available:
        return ['-c:v', 'h264_amf', '-quality', 'quality', '-qp_i', '18', '-qp_p', '20']
    if 'h264_qsv' in available:
        return ['-c:v', 'h264_qsv', '-preset', 'medium', '-global_quality', '18']
    return ['-c:v', 'libx264', '-preset', 'veryfast', '-crf', '18']


def warn_missing_deps():
    """Alerta o usuário sobre dependências ausentes na inicialização."""
    msgs = []
    if not check_deno():
        msgs.append(
            "⚠ Deno não encontrado!\n\n"
            "O yt-dlp agora exige o Deno (runtime JavaScript) para baixar "
            "vídeos do YouTube.\n\n"
            "Instale em: https://deno.com\n"
            "Ou via PowerShell:\n"
            "  winget install DenoLand.Deno\n\n"
            "Após instalar, FECHE e REABRA este programa."
        )
    if not check_ffmpeg():
        msgs.append(
            "⚠ ffmpeg não encontrado!\n\n"
            "O ffmpeg é necessário para mesclar vídeo e áudio e converter formatos.\n\n"
            "Baixe em: https://ffmpeg.org/download.html\n"
            "E adicione ao PATH do sistema."
        )
    if msgs:
        messagebox.showwarning("Dependências ausentes", "\n\n---\n\n".join(msgs))


# ---------------------------------------------------------------------------
# CONFIGURAÇÃO DE COOKIES DO BROWSER
# ---------------------------------------------------------------------------

def _get_opera_gx_profile() -> str | None:
    appdata = os.environ.get('APPDATA')
    if not appdata:
        return None
    perfil = os.path.join(appdata, 'Opera Software', 'Opera GX Stable')
    return perfil if os.path.isdir(perfil) else None


def _build_cookiesfrombrowser():
    """
    Opera GX como primeira opção; Chrome como fallback.
    Retorna tupla compatível com 'cookiesfrombrowser' do yt-dlp.
    """
    opera_profile = _get_opera_gx_profile()
    if opera_profile:
        return ('opera', opera_profile, None, None)
    return ('chrome', None, None, None)


def _is_browser_cookie_error(error: Exception) -> bool:
    """Identifica falhas ao localizar/ler cookies do navegador."""
    message = strip_ansi(str(error)).lower()
    return 'cookie' in message and any(
        phrase in message
        for phrase in ('could not find', 'unable to', 'failed to', 'database')
    )


# ---------------------------------------------------------------------------
# CONSTRUÇÃO DAS OPÇÕES DO YT-DLP
# ---------------------------------------------------------------------------

def build_ydl_opts(
    download_path: str,
    file_name: str,
    download_choice: str,   # '1'=vídeo, '2'=áudio, '3'=vídeo+áudio
    video_quality: str,
    audio_quality: str,
    progress_hook,
    postprocessor_hook=None,
    video_encoder_args: list[str] | None = None,
) -> dict:
    """
    Monta o dicionário de opções para o yt_dlp.YoutubeDL.

    Estratégia de cliente (2026):
    - Com cookies de browser (Opera GX / Chrome), o yt-dlp usa automaticamente
      tv_downgraded + web + web_safari — que é o conjunto correto para contas
      gratuitas logadas. NÃO forçamos player_client manualmente para não
      sobrescrever a lógica automática do yt-dlp.
    - O 'android_vr' NÃO aceita cookies de browser (usa OAuth) — por isso
      o yt-dlp o pula com aviso. Não o incluímos.
    - O EJS (challenge solver JS) é carregado via --remote-components ejs:github
      como fallback automático se o yt-dlp-ejs não estiver instalado.
    """

    # --- Seleção de formato ---
    if download_choice == '1':          # Apenas vídeo (sem áudio)
        if video_quality:
            fmt = f"bestvideo[height<={video_quality}][ext=mp4]/bestvideo[height<={video_quality}]/bestvideo"
        else:
            fmt = "bestvideo[ext=mp4]/bestvideo"

    elif download_choice == '2':        # Apenas áudio → MP3
        fmt = "bestaudio/best"

    else:                               # Vídeo + Áudio (padrão)
        if video_quality:
            fmt = (
                f"bestvideo[height<={video_quality}][ext=mp4]+bestaudio"
                f"/bestvideo[height<={video_quality}]+bestaudio"
                f"/best[height<={video_quality}]/best"
            )
        else:
            fmt = "bestvideo[ext=mp4]+bestaudio/bestvideo+bestaudio/best"

    # --- Pós-processamento (compatibilidade Adobe) ---
    # H.264 + AAC + yuv420p + faststart = funciona no Premiere e After Effects
    if video_encoder_args is None:
        video_encoder_args = get_video_encoder_args()
    ffmpeg_video_args = [
        *video_encoder_args,
        '-pix_fmt', 'yuv420p',  # obrigatório para Adobe
        '-movflags', '+faststart',
        '-c:a', 'aac',
        '-b:a', '192k',
    ]

    postprocessors = []
    postprocessor_args = {}

    if download_choice == '2':
        postprocessors.append({
            'key': 'FFmpegExtractAudio',
            'preferredcodec': 'mp3',
            'preferredquality': audio_quality if audio_quality else '320',
        })
    else:
        postprocessor_args['ffmpeg'] = ffmpeg_video_args

    # --- Cookies ---
    cookies_cfg = _build_cookiesfrombrowser()

    opts: dict = {
        'format': fmt,
        'outtmpl': os.path.join(download_path, f"{file_name}.%(ext)s"),
        'progress_hooks': [progress_hook],

        # NÃO forçamos player_client — com cookiesfrombrowser, o yt-dlp
        # escolhe automaticamente tv_downgraded+web+web_safari (conta gratuita)
        # ou tv_downgraded+web_creator+web (premium). Forçar sobrescreve isso.
        'extractor_args': {
            'youtube': {
                # Deixa o yt-dlp usar o conjunto padrão de clientes para conta logada.
                # Se quiser forçar explicitamente, descomente a linha abaixo:
                # 'player_client': ['tv_downgraded', 'web', 'web_safari'],
            }
        },

        # Cookies do browser (Opera GX → Chrome como fallback)
        'cookiesfrombrowser': cookies_cfg,

        # EJS: baixa automaticamente o challenge solver do GitHub se necessário
        # Resolve o "n challenge solving failed" sem precisar de Deno instalado
        # (Deno ainda é recomendado para melhor performance)
        'remote_components': ['ejs:github'],

        # Downloads paralelos → máxima velocidade
        'concurrent_fragment_downloads': 16,

        # Resiliência
        'retries': 10,
        'fragment_retries': 10,
        'socket_timeout': 30,
        'ignoreerrors': False,
        'hls_use_mpegts': True,

        # Saída
        'merge_output_format': 'mp4' if download_choice != '2' else None,
        'writethumbnail': False,
        'noplaylist': True,

        'postprocessors': postprocessors,
        'postprocessor_args': postprocessor_args,
    }

    if postprocessor_hook is not None:
        opts['postprocessor_hooks'] = [postprocessor_hook]

    if opts.get('merge_output_format') is None:
        opts.pop('merge_output_format', None)

    # Remove extractor_args vazio para não confundir o yt-dlp
    if not opts['extractor_args']['youtube']:
        del opts['extractor_args']

    return opts


# ---------------------------------------------------------------------------
# LÓGICA DE DOWNLOAD (roda em thread separada)
# ---------------------------------------------------------------------------

def _thread_download(ui: dict):
    root               = ui['root']
    url_entry          = ui['url_entry']
    folder_var         = ui['folder_var']
    file_name_entry    = ui['file_name_entry']
    download_var       = ui['download_var']
    video_quality_entry= ui['video_quality_entry']
    audio_quality_entry= ui['audio_quality_entry']
    progress_label     = ui['progress_label']
    progress_bar       = ui['progress_bar']
    conversion_bar     = ui['conversion_bar']
    encoder_label      = ui['encoder_label']
    btn_baixar         = ui['btn_baixar']

    # --- Validação ---
    url = url_entry.get().strip()
    if not url:
        messagebox.showerror("Erro", "Por favor, insira a URL do vídeo.")
        return

    download_path = folder_var.get()
    if not download_path:
        messagebox.showerror("Erro", "Por favor, selecione uma pasta de destino.")
        return

    file_name = file_name_entry.get().strip()
    if not file_name:
        messagebox.showerror("Erro", "Por favor, insira um nome para o arquivo.")
        return

    download_choice = download_var.get()
    video_quality   = video_quality_entry.get().strip()
    audio_quality   = audio_quality_entry.get().strip()
    video_encoder_args = get_video_encoder_args() if download_choice != '2' else []
    encoder_name = video_encoder_args[1] if video_encoder_args else None
    using_gpu_encoder = encoder_name in {'h264_nvenc', 'h264_amf', 'h264_qsv'}

    if download_choice == '2':
        encoder_text = 'Codificação de vídeo: não aplicável (áudio)'
    elif using_gpu_encoder:
        encoder_text = f'Codificação de vídeo: GPU selecionada ({encoder_name})'
    else:
        encoder_text = 'Codificação de vídeo: CPU (libx264)'
    root.after(0, lambda t=encoder_text: encoder_label.config(text=t))

    # --- Preparar UI ---
    root.after(0, lambda: progress_label.config(text="Iniciando conexões..."))
    root.after(0, lambda: progress_bar.pack())
    root.after(0, lambda: progress_bar.config(value=0))
    root.after(0, lambda: conversion_bar.pack_forget())
    root.after(0, lambda: btn_baixar.config(state="disabled"))

    # --- Progress hook ---
    def progress_hook(d: dict):
        status = d.get('status')

        if status == 'downloading':
            raw = d.get('_percent_str', '0%').replace('%', '').strip()
            raw = strip_ansi(raw)
            try:
                percent = float(raw)
            except ValueError:
                percent = 0.0

            speed = d.get('_speed_str', 'N/A')
            eta   = d.get('_eta_str', 'N/A')
            label = f"Baixando: {percent:.1f}% | Vel: {speed} | Restante: {eta}"

            root.after(0, lambda l=label, p=percent: (
                progress_label.config(text=l),
                progress_bar.config(value=p),
            ))

        elif status == 'finished':
            root.after(0, lambda: progress_label.config(
                text="Download concluído! Processando/Mesclando..."
            ))
            root.after(0, lambda: progress_bar.config(value=100))
            root.after(0, lambda: conversion_bar.pack())
            root.after(0, lambda: conversion_bar.config(mode='indeterminate'))
            root.after(0, lambda: conversion_bar.start(10))

    def postprocessor_hook(d: dict):
        if download_choice == '2':
            return
        if d.get('status') == 'started':
            if using_gpu_encoder:
                text = f'Codificando com GPU ({encoder_name})...'
            else:
                text = 'Codificando com CPU (libx264)...'
            root.after(0, lambda t=text: encoder_label.config(text=t))
        elif d.get('status') == 'finished':
            if using_gpu_encoder:
                text = f'Codificação concluída com encoder GPU: {encoder_name}'
            else:
                text = 'Codificação concluída com encoder CPU: libx264'
            root.after(0, lambda t=text: encoder_label.config(text=t))

    # --- Download ---
    opts = build_ydl_opts(
        download_path=download_path,
        file_name=file_name,
        download_choice=download_choice,
        video_quality=video_quality,
        audio_quality=audio_quality,
        progress_hook=progress_hook,
        postprocessor_hook=postprocessor_hook,
        video_encoder_args=video_encoder_args or None,
    )

    try:
        with yt_dlp.YoutubeDL(opts) as ydl:
            ydl.download([url])

    except yt_dlp.utils.DownloadError as e:
        if using_gpu_encoder:
            root.after(0, lambda: encoder_label.config(
                text=f'Falha ao usar GPU ({encoder_name}); codificação não confirmada.'
            ))
        # Cookies são opcionais para vídeos públicos. Uma base ausente ou
        # bloqueada pelo navegador não deve impedir a tentativa sem autenticação.
        if not opts.get('cookiesfrombrowser') or not _is_browser_cookie_error(e):
            raise
        opts.pop('cookiesfrombrowser', None)
        root.after(0, lambda: progress_label.config(
            text="Cookies do navegador indisponíveis; tentando sem cookies..."
        ))
        with yt_dlp.YoutubeDL(opts) as ydl:
            ydl.download([url])

        root.after(0, lambda: messagebox.showinfo(
            "Sucesso",
            "Download e processamento concluídos!\n"
            "O arquivo está pronto para uso no Premiere / After Effects."
        ))
        root.after(0, lambda: progress_label.config(text="Pronto!"))

    except yt_dlp.utils.DownloadError as e:
        erro = str(e)
        root.after(0, lambda: messagebox.showerror(
            "Erro no Download",
            f"yt-dlp reportou um erro:\n\n{erro}\n\n"
            "Dicas:\n"
            "• Verifique se a URL é válida\n"
            "• Atualize o yt-dlp: pip install -U yt-dlp\n"
            "• Instale o Deno (runtime JS): winget install DenoLand.Deno\n"
            "• Para vídeos privados ou com restrição de idade, faça login no navegador"
        ))
    except Exception as e:
        erro = str(e)
        root.after(0, lambda: messagebox.showerror("Erro Crítico", f"Falha inesperada:\n{erro}"))

    finally:
        root.after(0, lambda: conversion_bar.stop())
        root.after(0, lambda: conversion_bar.pack_forget())
        root.after(0, lambda: btn_baixar.config(state="normal"))


def iniciar_download(ui: dict):
    t = threading.Thread(target=_thread_download, args=(ui,), daemon=True)
    t.start()


# ---------------------------------------------------------------------------
# INTERFACE GRÁFICA
# ---------------------------------------------------------------------------

def build_ui() -> tk.Tk:
    root = tk.Tk()
    root.title("Downloader Profissional (Lives & Longos)")
    root.geometry("450x570")
    root.resizable(False, False)

    main_frame = tk.Frame(root, padx=10, pady=10)
    main_frame.pack(fill="both", expand=True)

    # URL
    tk.Label(main_frame, text="URL do vídeo (YouTube / Twitch):",
             font=("Arial", 10, "bold")).pack(pady=(0, 5))
    url_entry = tk.Entry(main_frame, width=50)
    url_entry.pack(pady=(0, 10))

    # Nome do arquivo
    tk.Label(main_frame, text="Nome do arquivo (sem extensão):",
             font=("Arial", 10, "bold")).pack(pady=(0, 5))
    file_name_entry = tk.Entry(main_frame, width=50)
    file_name_entry.pack(pady=(0, 10))

    # Tipo de download
    tk.Label(main_frame, text="Tipo de Download:",
             font=("Arial", 10, "bold")).pack(pady=(0, 5))
    download_var = tk.StringVar(value="3")
    frame_radio = tk.Frame(main_frame)
    frame_radio.pack()
    tk.Radiobutton(frame_radio, text="Apenas Vídeo",  variable=download_var, value="1").pack(side="left", padx=5)
    tk.Radiobutton(frame_radio, text="Apenas Áudio",  variable=download_var, value="2").pack(side="left", padx=5)
    tk.Radiobutton(frame_radio, text="Vídeo + Áudio", variable=download_var, value="3").pack(side="left", padx=5)

    # Qualidade de vídeo
    tk.Label(main_frame, text="Qualidade Vídeo (ex: 1080, 720 — vazio = Máxima):").pack(pady=(10, 0))
    video_quality_entry = tk.Entry(main_frame, width=20)
    video_quality_entry.pack()

    # Qualidade de áudio
    tk.Label(main_frame, text="Qualidade Áudio MP3 (ex: 192, 320 — vazio = 320):").pack(pady=(5, 0))
    audio_quality_entry = tk.Entry(main_frame, width=20)
    audio_quality_entry.pack(pady=(0, 10))

    # Pasta de destino
    folder_var = tk.StringVar()

    def escolher_pasta():
        pasta = filedialog.askdirectory()
        if pasta:
            folder_var.set(pasta)

    tk.Button(main_frame, text="Selecionar Pasta de Destino", command=escolher_pasta).pack(pady=5)
    tk.Label(main_frame, textvariable=folder_var, fg="blue", wraplength=400).pack(pady=(0, 15))

    # Progresso
    progress_label = tk.Label(main_frame, text="Aguardando...", fg="gray")
    progress_label.pack()

    encoder_label = tk.Label(main_frame, text="Codificação de vídeo: aguardando", fg="gray")
    encoder_label.pack(pady=(2, 6))

    progress_bar   = ttk.Progressbar(main_frame, orient="horizontal", length=350, mode="determinate")
    conversion_bar = ttk.Progressbar(main_frame, orient="horizontal", length=350, mode="indeterminate")

    ui = {
        'root':               root,
        'url_entry':          url_entry,
        'folder_var':         folder_var,
        'file_name_entry':    file_name_entry,
        'download_var':       download_var,
        'video_quality_entry':video_quality_entry,
        'audio_quality_entry':audio_quality_entry,
        'progress_label':     progress_label,
        'progress_bar':       progress_bar,
        'conversion_bar':     conversion_bar,
        'encoder_label':      encoder_label,
        'btn_baixar':         None,
    }

    btn_baixar = tk.Button(
        main_frame,
        text="INICIAR DOWNLOAD",
        command=lambda: iniciar_download(ui),
        bg="#4CAF50", fg="white",
        font=("Arial", 12, "bold"),
        height=2,
    )
    btn_baixar.pack(fill="x", pady=20)
    ui['btn_baixar'] = btn_baixar

    return root


# ---------------------------------------------------------------------------
# ENTRY POINT
# ---------------------------------------------------------------------------

if __name__ == "__main__":
    root = build_ui()
    # Verifica dependências após a janela abrir (não bloqueia a inicialização)
    root.after(500, warn_missing_deps)
    root.mainloop()
