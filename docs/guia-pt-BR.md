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
4. **Funnel:** publique só um caminho aleatório na porta da Funnel apontando para `http://127.0.0.1:<porta ponte>`, sem usar `reset` e sem mexer no que já está publicado. A tailnet precisa ter HTTPS ligado e o atributo `funnel` liberado para a máquina naquela porta.

## Regras que evitaram problemas

- **Provar antes de expor.** Suba o sshd e a ponte, e prove que cada porta tem uma única escuta em 127.0.0.1, do processo certo, com a config efetiva esperada (`sshd -T -f`). Só depois publique na Funnel.
- **Prova positiva, não lista de proibidos.** Compare os arquivos byte a byte com o que você escreveu, exija unidades sem drop-in e confira a linha de comando exata dos processos. O OpenSSH reescreve o título do listener para `sshd: <argv> [listener] N of A-B startups`, então compare com esse formato.
- **Um rollback só.** Se qualquer passo falhar, desfaça só o que esta execução criou. Se não der para tirar a publicação, pare a ponte e o sshd: nada pode continuar respondendo atrás de um caminho publicado.
- **Manifesto.** Registre o que foi criado, e faça o script de desfazer apagar só o que estiver no manifesto.
- **Nunca mexa no sshd principal.** Nada de `Match` ou regra nova nele, porque é fácil trancar o próprio dono para fora.
- **Confira publicações antigas.** Antes de subir, verifique que nada no serve/Funnel já aponta para as portas do agente, em qualquer forma de loopback.

## Segredos

- O caminho da Funnel é gerado na própria máquina e vai direto para o cofre do agente. Nunca passa por mensagem nem por linha de comando.
- A chave privada do agente fica no cofre. O dono vê só a chave pública.
- O agente confere o fingerprint da host key em toda conexão (por exemplo, com `KnownHostsCommand`, que só aceita o fingerprint conhecido).

## Trabalho como o usuário principal (opcional)

Se o dono quiser que o agente trabalhe no perfil dele, não abra o sshd dedicado para esse usuário. O caminho é:

1. O agente entra na conta dele, por chave.
2. Abre um shell interativo (com pty) e roda `su - <usuário do dono>`.
3. Digita no prompt a senha que o dono salvou no cofre do agente. Ela nunca vai em comando, mensagem ou log.
4. Sudo, quando o dono pedir, a partir daí, com a mesma senha.

Assim, virar o dono exige duas coisas: a chave e a senha. O su precisa rodar dentro de um shell interativo; se for rodado direto como comando, um Ctrl-C derruba a sessão inteira.

## Testes antes de dar por pronto

- De fora: o WebSocket responde 101, a host key confere e a chave autentica.
- Na conta do agente: `id` mostra só os grupos esperados, e `sudo -n -l` é recusado.
- Encaminhamentos `-L`, `-R`, `-D` e `-W` são recusados.
- Desfazer: depois de rodar, nada escuta nas portas do agente e nada fica publicado.

## Revogar

- Rode o script de desfazer: ele tira a publicação, para as unidades, encerra as sessões e apaga o que está no manifesto.
- Ou, para algo mais rápido: tire a linha da chave, ou troque a senha do usuário principal.
