# Bruno Cut

Editor web local que remove pausas longas, transcreve a fala com Whisper, queima legendas no vídeo, reduz ruído e nivela o volume. Também oferece prévia e corte manual.

## Requisitos

- Python 3.10 ou mais recente
- FFmpeg e `ffprobe` instalados e disponíveis no `PATH` (com suporte ao filtro `subtitles`/libass)
- conexão à internet na primeira edição automática para baixar o modelo Whisper `small`
- cerca de 1 GB de espaço livre para o modelo de transcrição

Instalação do FFmpeg:

- Ubuntu/Debian: `sudo apt install ffmpeg` (instale também o pacote de libass da distribuição se o filtro `subtitles` não estiver incluído)
- macOS com Homebrew: `brew install ffmpeg`
- Windows: instale uma distribuição do FFmpeg com libass e adicione a pasta `bin` ao `PATH`

Instale as dependências Python:

```bash
python3 -m pip install -r requirements.txt
```

## Iniciar

```bash
python3 app.py
```

Abra <http://127.0.0.1:8501> e envie um vídeo de até 250 MB. Clique em **Editar automaticamente** para remover silêncios de pelo menos 0,8 s, mantendo 0,2 s de respiro nas bordas, transcrever e queimar legendas, reduzir ruído e normalizar a voz. A transcrição detecta o idioma automaticamente. O Whisper roda localmente; o modelo é baixado uma vez. **Fazer corte manual** mantém o fluxo simples de corte por início/fim. Se o navegador não reproduzir o formato original, o app cria uma prévia MP4 compatível.

O servidor escuta apenas em `127.0.0.1`, por segurança. Os arquivos enviados e exportados ficam no computador em `exports/`; não compartilhe essa pasta. Para limpar arquivos antigos, feche o app e remova os arquivos dentro dela.

## Testes

```bash
python3 -m unittest
```
