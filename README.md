# Publicador automático da @plamevspet

Este repositório é a "caixa de correio" entre o Claude e a VPS.

- **fila/**: o Claude coloca aqui os posts aprovados, um arquivo `.json` por post.
- **status/**: a VPS devolve aqui o que publicou (`estado.json` e `registro.jsonl`).
- **vps/**: o programa que roda na VPS.

A VPS confere a fila a cada 2 minutos e publica pela API oficial do Instagram no
horário de cada post. Seu computador pode ficar desligado.

---

## Instalação (uma vez só, uns 20 minutos)

### 1. Contratar a VPS na Locaweb

- Plano **VPS 1 GB Linux**.
- Sistema: **Ubuntu 26.04** (se a Locaweb ainda não oferecer, **Ubuntu 24.04**), sem imagem pré-configurada.
- Crie uma senha de root forte e guarde num gerenciador de senhas.
- Anote o **IP** da VPS.

### 2. Criar a chave de acesso da VPS ao GitHub

Entre na VPS pelo terminal do seu computador (no Windows, abra o **PowerShell**;
no Mac, o **Terminal**) com `ssh root@IP_DA_VPS` e a senha de root. Depois cole:

```bash
apt-get update -q && apt-get install -y -q git
mkdir -p /root/.ssh && ssh-keygen -t ed25519 -N "" -f /root/.ssh/fila_deploy -C fila-vps
cat /root/.ssh/fila_deploy.pub
```

Copie a linha que começa com `ssh-ed25519`. No GitHub, abra este repositório e vá em
**Settings > Deploy keys > Add deploy key**. Cole a linha, dê o nome `VPS`, marque
**Allow write access** e salve.

### 3. Baixar o repositório e instalar

Troque `SEU_USUARIO` pelo seu usuário do GitHub e cole no mesmo terminal:

```bash
GIT_SSH_COMMAND="ssh -i /root/.ssh/fila_deploy -o StrictHostKeyChecking=accept-new" \
  git clone git@github.com:SEU_USUARIO/plamevspet-fila.git /opt/fila/repo
bash /opt/fila/repo/vps/install.sh
```

No final, o instalador mostra:

- o endereço público das mídias;
- o **tópico de alertas**. Instale o app **ntfy** no celular (Android ou iPhone) e
  assine esse tópico. É por ali que a VPS avisa se algo falhar.

### 4. Conectar a conta do Instagram

Isso é feito junto com o Claude, pelo seu Chrome, no Gerenciador de Negócios da Meta:

1. criar um app do tipo **Empresa** em developers.facebook.com;
2. criar um **usuário do sistema** (admin) no Gerenciador de Negócios e dar a ele acesso
   à página do Facebook e à conta do Instagram;
3. gerar o token desse usuário com as permissões `instagram_basic`,
   `instagram_content_publish`, `pages_show_list` e `pages_read_engagement`,
   com validade **Nunca**;
4. pegar o **ID da conta do Instagram**.

Depois coloque os dois valores na VPS:

```bash
nano /etc/fila/config.env      # preencha IG_USER_ID e ACCESS_TOKEN, salve com Ctrl+O, saia com Ctrl+X
```

O token fica **só na VPS**. Nunca mande o token pelo chat nem coloque no GitHub.

### 5. Testar

```bash
sudo -u fila bash -c 'set -a; . /etc/fila/config.env; python3 /opt/fila/repo/vps/fila.py saude'
sudo -u fila bash -c 'set -a; . /etc/fila/config.env; python3 /opt/fila/repo/vps/fila.py testar-alerta'
```

O primeiro deve mostrar `conta OK: @plamevspet`. O segundo deve chegar no seu celular.

---

## Música de fundo nos Reels

A VPS junta a música ao vídeo antes de publicar (campo `"audio"` do post; veja
`fila/EXEMPLO.json.txt`). Para isso ela precisa do **ffmpeg**, instalado uma vez:

```bash
apt-get update -q && apt-get install -y -q ffmpeg
```

O `status/estado.json` mostra `"ffmpeg": true` quando ele está instalado, e cada
Reels com música mostra `"musica": true` quando o vídeo com a faixa ficou pronto.

## No dia a dia

Você não precisa fazer nada. Se quiser conferir:

```bash
sudo -u fila bash -c 'set -a; . /etc/fila/config.env; python3 /opt/fila/repo/vps/fila.py status'
journalctl -u fila.service --since today
```

Alertas que podem chegar no celular:

| Alerta | O que fazer |
| --- | --- |
| Falha ao publicar | Avise o Claude; ele confere o erro e reagenda |
| Post perdido | A VPS ficou fora do ar mais de 6 horas; o Claude reagenda |
| Publicador precisa de atenção | Geralmente o token foi invalidado (senha trocada, acesso removido); gere outro |
| Fila sem atualizar | A VPS perdeu acesso ao GitHub; confira a chave de implantação |
| Mídia não ficou pronta | Um link expirou ou a música não entrou no vídeo (por exemplo, falta o ffmpeg); avise o Claude |

## Limitações

- Stories saem **sem figurinhas** (link, enquete, caixinha). A API do Instagram não
  publica figurinhas. Stories com figurinha você posta pelo celular.
- Se o certificado HTTPS do endereço `sslip.io` falhar, troque o endereço no
  `/etc/caddy/Caddyfile` e no `MEDIA_BASE_URL` por um domínio ou subdomínio seu
  apontado para o IP da VPS e rode `systemctl reload caddy`.
