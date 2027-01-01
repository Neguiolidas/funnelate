# Acesso SSH de um agente a uma máquina Linux pela Tailscale Funnel: guia genérico

Este é um guia de técnica. Não tem credenciais, nomes de máquina, usuários reais nem caminhos de ninguém. Troque tudo o que estiver entre `< >` pelos seus valores.

## Ideia

O agente precisa de um shell na máquina, vindo da internet, sem abrir porta no roteador e sem expor o sshd principal. A cadeia fica assim:

```
agente --wss--> https://<máquina>.<tailnet>.ts.net:<porta funnel>/<caminho secreto>
       --> Funnel (tailscaled) --> 127.0.0.1:<porta ponte> (websockify)
       --> 127.0.0.1:<porta sshd agente> (sshd dedicado) --> conta do agente
```

Há três barreiras: o caminho secreto (fraco, serve para reduzir ruído), a chave SSH (a barreira real) e o fato de a conta ser sem privilégios.

Alguns ambientes de agente só deixam sair requisição HTTPS comum e bloqueiam WebSocket. Para eles existe o transporte HTTPS: a cadeia é a mesma, mas a ponte é o `http-bridge.py` e o cliente é o `client/https-proxy.js`.

## Peças

1. **Conta própria do agente.** Um usuário comum, sem sudo e sem grupos extras (`docker`, `adm`, `sudo` etc.). Recomendado: um teto de recursos (por exemplo, `MemoryMax`/`TasksMax` num slice do systemd) para que um comando pesado não derrube a máquina.
2. **sshd dedicado**, com config própria e sem mexer no sshd principal:
   ```
   Port <porta sshd agente>
   ListenAddress 127.0.0.1
   HostKey /etc/ssh/<agente>-sshd_host_ed25519_key
   AuthorizedKeysFile /etc/ssh/<agente>-chaves/%u
   AllowUsers <agente>
   PermitRootLogin no
   AuthenticationMethods publickey
   PasswordAuthentication no
   KbdInteractiveAuthentication no
   AllowTcpForwarding no
   AllowStreamLocalForwarding no
   AllowAgentForwarding no
   X11Forwarding no
   PermitTunnel no
   PermitUserEnvironment no
   MaxAuthTries 3
   ```
   A chave autorizada fica num arquivo de root, fora da home do agente, com a linha `restrict,pty <chave pública>`.
3. **Ponte WebSocket:** `websockify 127.0.0.1:<porta ponte> 127.0.0.1:<porta sshd agente>`, numa unidade systemd com `DynamicUser=yes` e `NoNewPrivileges=yes`.
   **Ou a ponte HTTPS** (`TRANSPORT=https`): `python3 -IS http-bridge.py 127.0.0.1:<porta ponte> 127.0.0.1:<porta sshd agente>`, também com `DynamicUser=yes`, sem capacidades e falando só com o loopback. Como funciona:
   - Cada requisição termina sozinha. Nada fica em streaming, então um proxy que segura a resposta inteira não atrapalha.
   - Os bytes são numerados nos dois sentidos. Uma requisição pode se perder, ser cortada ou chegar duas vezes sem perder nem repetir nada.
   - Uma queda de rede de até uns 100 segundos não derruba a sessão. Se a ponte reiniciar, a sessão acaba.
   - Os limites são 16 sessões, 64 conexões, 1 MiB por requisição e 256 MB de memória.
   - Digitar tem a mesma latência do WebSocket. Transferência grande fica cerca de 1,5 vez mais lenta (medido com 100 ms de ida e volta).
4. **Funnel:** publique só um caminho aleatório na porta da Funnel apontando para `http://127.0.0.1:<porta ponte>`, sem usar `reset` e sem mexer no que já está publicado. A tailnet precisa ter HTTPS ligado e o atributo `funnel` liberado para a máquina naquela porta.
   - **Porta já usada por outro programa:** com `FUNNEL_SHARED=yes`, o caminho do agente entra ao lado dos que já existem, e o desinstalador tira só ele. Isso só vale se a porta já estiver aberta na Funnel. A Funnel abre a porta inteira, então ligá-la numa porta privada da tailnet publicaria os outros caminhos dela.

## Antes de instalar: o agente consegue sair?

Muitos ambientes de agente só deixam sair para endereços liberados um a um. Libere o endereço exato da máquina (`<máquina>.<tailnet>.ts.net`) e teste do lado do agente:

```bash
curl -sS -o /dev/null -w '%{http_code}\n' https://<máquina>.<tailnet>.ts.net/
```

- **`404`, ou outra resposta da máquina:** o agente chega nela.
- **`CONNECT tunnel failed, response 403`:** a regra de rede do ambiente não libera esse endereço.
- **Erro de conexão, DNS ou TLS:** não prova nada se a Funnel ainda não publica nada nessa porta. Se já publica, é o ambiente que está bloqueando.

Alguns ambientes cortam toda porta que não seja a 443, sem avisar. Se a 8443 falha e a 443 responde, use o transporte HTTPS na 443.

## Regras que evitaram problemas

- **Provar antes de expor.** Suba o sshd e a ponte, e prove que cada porta tem uma única escuta em 127.0.0.1, do processo certo, com a config efetiva esperada (`sshd -T -f`). Só depois publique na Funnel.
- **Prova positiva, não lista de proibidos.** Compare os arquivos byte a byte com o que você escreveu, exija unidades sem drop-in e confira a linha de comando exata dos processos. O OpenSSH reescreve o título do listener para `sshd: <argv> [listener] N of A-B startups`, então compare com esse formato.
- **Um rollback só.** Se qualquer passo falhar, desfaça só o que esta execução criou. Se não der para tirar a publicação, pare a ponte e o sshd: nada pode continuar respondendo atrás de um caminho publicado.
- **Manifesto.** Registre o que foi criado, e faça o script de desfazer apagar só o que estiver no manifesto.
- **Nunca mexa no sshd principal.** Nada de `Match` ou regra nova nele, porque é fácil trancar o próprio dono para fora.
- **Confira publicações antigas.** Antes de subir, verifique que nada no serve/Funnel já aponta para as portas do agente, em qualquer forma de loopback.

## O que a ponte HTTPS muda na segurança

- As barreiras são as mesmas: quem tem o caminho chega só ao sshd do agente, que continua pedindo a chave. O SSH vai cifrado por dentro, e o cliente confere a host key.
- O websockify é um programa empacotado e muito usado. O `http-bridge.py` é código novo, com cerca de 350 linhas que leem requisições vindas da internet. Por isso a unidade dele é mais fechada.
- Quem souber o caminho consegue ocupar as 16 sessões e deixar o agente de fora. As paradas são liberadas em 120 segundos.
- Se o cliente morrer sem se despedir, a sessão dele ainda fica aberta por até 120 segundos.

## Segredos

- O caminho da Funnel é gerado na própria máquina e vai direto para o cofre do agente. Nunca passa por mensagem nem por linha de comando.
- Se o agente não tem cofre, ele pode receber o caminho cifrado para uma chave dele. O `handoff.sh` faz isso: numa linha só vão host, porta, conta, fingerprint e caminho. O passo a passo com `openssl` está em [OPERATIONS.md](OPERATIONS.md#hand-the-secrets-to-the-agent).
- A chave privada do agente fica no cofre. O dono vê só a chave pública.
- O agente confere o fingerprint da host key em toda conexão (por exemplo, com `KnownHostsCommand`, que só aceita o fingerprint conhecido).

## Se a instalação parar no meio

Quando o setup para nas verificações, nada foi instalado. Só ficam a conta e o `/etc/funnelate/<agente>.conf`. Corrija o que ele apontou e rode o `install.sh` de novo com o mesmo usuário: ele oferece trocar a configuração. O `uninstall.sh` não tem o que desfazer nesse caso.

## Agente em máquina temporária

Muitos agentes rodam em máquinas que são trocadas de tempos em tempos, e a chave SSH, a `seal.key` e o caminho somem junto. Não precisa reinstalar. O agente roda `node client/funnelate.js request`, e o dono roda na máquina o comando que aparece:

```bash
sudo bash /opt/funnelate/handoff.sh '<seal key>' '<chave pública SSH do agente>'
```

Ele troca a chave SSH e devolve uma linha cifrada, que pode ir pelo chat. A pasta `client/` também é um plugin do Claude, com uma skill que conduz o agente por esses passos. Para instalar, adicione `Neguiolidas/funnelate` como marketplace e instale o `funnelate` por ele.

À mão:

1. O agente cria as duas chaves de novo e manda as partes públicas.
2. O dono troca a chave na máquina:
   ```bash
   K='<nova chave pública>'      # a linha inteira: ssh-ed25519 AAAA... nome
   echo "restrict,pty $K" | sudo tee /etc/ssh/funnelate-<agente>-keys/<agente> >/dev/null
   sudo sed -i "s|^AGENT_KEY=.*|AGENT_KEY=$K|" /etc/funnelate/<agente>.conf
   ```
3. O dono manda o caminho de novo, cifrado para a nova `seal.pub`.

A chave antiga deixa de valer para novos logins na hora, sem reiniciar nada, e o fingerprint da host key continua o mesmo. Se alguém pode ter lido a máquina antiga, troque também o caminho.

## Trabalho como o usuário principal (opcional)

Se o dono quiser que o agente trabalhe no perfil dele, não abra o sshd dedicado para esse usuário. O caminho é:

1. O agente entra na conta dele, por chave.
2. Abre um shell interativo (com pty) e roda `su - <usuário do dono>`.
3. Digita no prompt a senha que o dono salvou no cofre do agente. Ela nunca vai em comando, mensagem ou log.
4. Sudo, quando o dono pedir, a partir daí, com a mesma senha.

Assim, virar o dono exige duas coisas: a chave e a senha. O su precisa rodar dentro de um shell interativo; se for rodado direto como comando, um Ctrl-C derruba a sessão inteira.

## Testes antes de dar por pronto

- De fora: a ponte responde (no WebSocket, com 101), a host key confere e a chave autentica.
- Na conta do agente: `id` mostra só os grupos esperados, e `sudo -n -l` é recusado.
- Encaminhamentos `-L`, `-R`, `-D` e `-W` são recusados.
- Desfazer: depois de rodar, nada escuta nas portas do agente e nada fica publicado.

## Revogar

- Rode o script de desfazer: ele tira a publicação, para as unidades, encerra as sessões e apaga o que está no manifesto.
- Ou, para algo mais rápido: tire a linha da chave, ou troque a senha do usuário principal.
