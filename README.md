---
title: ClipForge
emoji: 🎬
colorFrom: blue
colorTo: purple
sdk: docker
app_port: 8000
---

# ClipForge

Clone enxuto do [SupoClip](https://github.com/FujiwaraChoki/supoclip): transforma vídeos longos
(podcasts, lives, palestras) em clipes verticais 9:16 prontos para TikTok, Reels e Shorts.

O código foi escrito do zero a partir da descrição pública do projeto original; não copia o código dele.

## O que ele faz

1. **Entrada**: link (YouTube, Twitch, Kick e qualquer site suportado pelo `yt-dlp`) ou upload de arquivo.
2. **Transcrição** com timestamps por palavra: AssemblyAI (nuvem) ou Whisper local (`faster-whisper`).
3. **Seleção por IA**: um LLM (Anthropic, ou qualquer API compatível com OpenAI, como OpenAI, OpenRouter e Ollama)
   escolhe os melhores trechos e dá notas de gancho, engajamento, valor e compartilhamento.
   Vídeos longos são analisados em janelas de 30 min.
4. **Validação**: limites ajustados às palavras reais, duração forçada, sobreposições removidas.
5. **Render** com ffmpeg: recorte 9:16 centrado no rosto (OpenCV), legendas palavra por palavra
   com destaque, título-gancho nos primeiros segundos e 3 estilos de legenda.
6. **Interface web** com progresso em tempo real (SSE), player, notas e download de cada clipe.
7. **Modo sem fala**: se o vídeo não tem fala (música, edits, gameplay mudo), o sistema não falha.
   Ele escolhe os trechos pela energia do áudio, variação sonora e cortes de cena, sem legenda e sem
   gastar créditos de LLM. Vídeos curtos (até a duração máxima) são usados por inteiro.
8. **Editor de cortes**: ajuste início/fim de um clipe, divida em dois no ponto atual do player ou
   junte vários clipes do mesmo projeto num só. Tudo é re-renderizado a partir do vídeo original,
   com legenda e título-gancho refeitos.
9. **Publicação direta no YouTube** (OAuth 2.0): conecte sua conta, publique um clipe com título,
   descrição e visibilidade, ou agende o horário. Clipes de até 3 min recebem `#Shorts`.
10. **Publicação no TikTok**: envie aos rascunhos do app ou poste direto (ver limites abaixo).

## Como rodar

### Docker
```bash
cp .env.example .env      # preencha ASSEMBLY_AI_API_KEY e ANTHROPIC_API_KEY
docker compose up -d --build
```
Abra http://localhost:8000

### Local
Requer Python 3.10+, `ffmpeg` e uma fonte instalada (padrão: DejaVu Sans).
```bash
pip install -r requirements.txt
cp .env.example .env && set -a && . ./.env && set +a
uvicorn app.main:app --port 8000
```

## Publicar no YouTube: configuração

1. No [Google Cloud Console](https://console.cloud.google.com/), crie um projeto e ative a **YouTube Data API v3**.
2. Em *Tela de permissão OAuth*, configure o app e adicione sua conta como **usuário de teste**.
3. Crie uma credencial **ID do cliente OAuth** do tipo *Aplicativo da Web* e cadastre o URI de redirecionamento
   `http://localhost:8000/api/youtube/callback` (ou `<PUBLIC_URL>/api/youtube/callback`).
4. Preencha `GOOGLE_CLIENT_ID`, `GOOGLE_CLIENT_SECRET` e `PUBLIC_URL` no `.env` e reinicie.
5. Clique em **Conectar YouTube** no topo da página.

Observações:
- Os tokens ficam em texto no SQLite local (`data/clipforge.db`). Proteja a pasta `data/`.
- A documentação do Google sobre vídeos enviados por projetos **não verificados** é inconsistente: algumas
  páginas dizem que ficam travados como *privados* até uma auditoria, outras que a restrição foi removida.
  Por isso a visibilidade padrão é *Privado*. Se um envio "público" aparecer como privado, é essa trava.
- O envio custa cota da API (por padrão, cerca de 100 envios por dia por projeto).

## Publicar no TikTok: configuração

Dois modos, escolhidos na janela de publicação:
- **Rascunhos** (padrão): o vídeo vai para o app do TikTok e você revisa e publica por lá. Usa o escopo `video.upload`.
- **Postar direto**: usa o escopo `video.publish`. **Enquanto o seu app não passar pela auditoria do TikTok**, todo post
  sai como *privado* ("Só eu"), a conta precisa estar privada na hora do post e no máximo 5 usuários postam em 24 h.

Passos:
1. Em [developers.tiktok.com](https://developers.tiktok.com/apps), crie um app e adicione os produtos **Login Kit** e
   **Content Posting API** (ative *Direct Post*). Peça os escopos `user.info.basic`, `video.upload` e `video.publish`.
2. O TikTok exige redirect URI em **HTTPS**. Em uso local, crie um túnel (por exemplo, `ngrok http 8000`) e use o
   endereço HTTPS dele em `PUBLIC_URL` no `.env`.
3. Cadastre o redirect URI `<PUBLIC_URL>/api/tiktok/callback` no app do TikTok.
4. Preencha `TIKTOK_CLIENT_KEY` e `TIKTOK_CLIENT_SECRET` no `.env` e reinicie.
5. Abra o ClipForge pelo endereço HTTPS do túnel e clique em **Conectar TikTok**.

Observações:
- Até o app ser aprovado, o TikTok pode limitar o uso a contas adicionadas como testadoras no painel do app.
- A janela mostra apenas as visibilidades que o TikTok liberou para a sua conta, e respeita o limite de duração dela.
- Limites diários de posts por conta são aplicados pelo TikTok e aparecem como mensagem de erro.
- Esta integração foi testada só contra uma API simulada, não contra o TikTok de verdade.

## API

| Método | Rota | Descrição |
|---|---|---|
| POST | `/api/tasks` | Cria tarefa (form: `url` ou `file`, `max_clips`, `min_seconds`, `max_seconds`, `caption_style`, `hook_titles`) |
| GET | `/api/tasks` | Lista tarefas |
| GET | `/api/tasks/{id}` | Detalhe com clipes |
| GET | `/api/tasks/{id}/events` | Progresso em tempo real (SSE) |
| DELETE | `/api/tasks/{id}` | Remove tarefa e arquivos |
| GET | `/api/clips/{id}/video` | MP4 do clipe (`?download=1` para baixar) |
| POST | `/api/clips/{id}/trim` | Ajusta início/fim (`{"start","end"}`, em segundos do vídeo original) |
| POST | `/api/clips/{id}/split` | Divide em dois (`{"at"}`) |
| POST | `/api/tasks/{id}/merge` | Une clipes (`{"clip_ids":[...]}`) em um novo clipe |
| DELETE | `/api/clips/{id}` | Remove um clipe |
| GET | `/api/youtube/status` | Estado da conexão com o YouTube |
| GET | `/api/youtube/connect` | Inicia o OAuth (redireciona ao Google) |
| POST | `/api/youtube/disconnect` | Revoga e apaga os tokens |
| POST | `/api/clips/{id}/publish/youtube` | Publica (`{"title","description","privacy","publish_at"}`) |
| GET | `/api/tiktok/status` | Estado da conexão com o TikTok |
| GET | `/api/tiktok/connect` | Inicia o OAuth (redireciona ao TikTok) |
| GET | `/api/tiktok/creator` | Visibilidades e limites liberados para a conta |
| POST | `/api/tiktok/disconnect` | Revoga e apaga os tokens |
| POST | `/api/clips/{id}/publish/tiktok` | Envia (`{"title","mode":"inbox\|direct","privacy",...}`) |
| GET | `/api/health` | Estado da configuração |

## Estrutura
```
app/config.py      variáveis de ambiente e estilos de legenda
app/db.py          SQLite (tarefas e clipes)
app/pipeline.py    download, transcrição, LLM, recorte, legendas ASS, ffmpeg
app/editor.py      cortar, dividir e juntar clipes
app/youtube.py     OAuth e upload resumável para o YouTube
app/main.py        API FastAPI, fila em threads, SSE
static/index.html  interface
```

## Diferenças em relação ao SupoClip original

Não incluídos: login/contas, cobrança, Postgres + Redis + worker ARQ, B-roll e transições,
publicação em Instagram, ciclo de métricas, servidor MCP e painel admin.
Aqui há um único usuário, SQLite e uma fila em threads (`WORKERS` controla a concorrência).
O enquadramento é fixo por clipe (mediana da posição dos rostos), não um rastreamento quadro a quadro.

## Licença

O SupoClip original usa a *SupoClip Noncommercial Source License*: uso comercial por empresas, agências
e hospedagem paga exige permissão da Shiori LLC. Este projeto é uma reimplementação independente, mas
se você o usar comercialmente, confira se isso não conflita com o escopo da licença original.
