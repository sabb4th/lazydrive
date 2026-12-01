# LazyDrive

LazyDrive monta o Google Drive como uma pasta local e automatiza backups incrementais com o rclone. Use a interface no terminal para navegar pelo Drive, gerenciar backups e acompanhar logs, ou rode os mesmos fluxos pela CLI. O projeto usa Python 3.11+ e a biblioteca padrão.

## Instalação

No Arch Linux ou Omarchy, instale as ferramentas usadas pelo LazyDrive.

```bash
sudo pacman -S python rclone fuse3
git clone --branch v0.2.0 https://github.com/sabb4th/lazydrive.git
cd lazydrive
./bin/lazydrive --version
```

O FUSE é necessário para montar o Drive. O agendamento e a montagem no login usam `systemd --user`. Com o Strata instalado, o LazyDrive adiciona o ponto de montagem aos favoritos GTK. Para abrir a pasta sem o Strata, o LazyDrive tenta usar `xdg-open`.

Para chamar `lazydrive` de qualquer diretório, adicione um link a um diretório do seu `PATH`. No exemplo, `~/.local/bin` precisa estar no `PATH`.

```bash
mkdir -p ~/.local/bin
ln -s "$(pwd)/bin/lazydrive" ~/.local/bin/lazydrive
```

## Primeiros passos

```bash
./bin/lazydrive auth
./bin/lazydrive mount
./bin/lazydrive
```

O primeiro comando abre a autenticação do Google. A montagem usa `~/GoogleDrive` por padrão. Na TUI, pressione **Espaço** ou clique em **Ações** para ver o que dá para fazer no painel em foco.

| Controle | O que faz |
| --- | --- |
| `Tab` / `Shift+Tab` | Troca de painel |
| `[` / `]` | Troca de aba |
| `Espaço` / botão direito | Abre o menu contextual |
| Digitar no menu | Filtra as ações pelo nome |
| `↑` / `↓` e `Enter` | Escolhe e executa uma ação |
| `Esc` | Limpa a busca ou fecha o menu |
| `?` | Mostra os atalhos |
| `x` | Cancela um backup em andamento |

Em **Backups**, adicione uma pasta e escolha **Simular** para conferir a operação antes de enviar arquivos. Em **Cofre & Regras**, a aba **Snapshots** permite inspecionar ou restaurar o histórico. Ao restaurar, escolha o destino local, aguarde a simulação e confirme a cópia. A aba **Regras** reúne limites de banda, padrões de exclusão e retenção.

## Backups pela CLI

Os exemplos abaixo presumem que o link no `PATH` foi criado. Você também pode usar `./bin/lazydrive` a partir do repositório.

```bash
lazydrive backup add ~/Documentos
lazydrive backup list
lazydrive backup run --dry-run
lazydrive backup run
lazydrive backup schedule daily
lazydrive backup schedule 'Mon,Fri 22:00' --folder Documentos
lazydrive backup schedule show
```

- **`copy`** é o modo padrão. Envia arquivos novos ou atualizados, sem apagar do destino o que foi removido da origem.
- **`sync`** espelha a origem no destino. Arquivos remotos substituídos ou removidos pelo espelhamento vão para `_historico/`. A limpeza segue a política de retenção configurada.

Na TUI, **Agenda & Histórico** configura a frequência global. No painel **Backups**, `s` edita a agenda da pasta selecionada, que pode herdar a global, ter frequência própria ou ficar fora do agendamento. Frequências aceitas incluem `hourly`, `daily`, `weekly`, `every:4h` e dias com horário, como `Mon,Fri 22:00`.

## Configuração e diagnóstico

A configuração fica em `~/.config/lazydrive/config.toml` por padrão e respeita `XDG_CONFIG_HOME`.

```bash
lazydrive status --quota
lazydrive doctor
lazydrive backup config show
lazydrive backup exclude list
lazydrive backup prune --dry-run
lazydrive mount --enable-autostart
```

A aba **Comandos** da TUI mostra as chamadas feitas ao rclone e ao systemd, com duração e código de saída. A aba **Logs** acompanha a execução do backup. Para consultar todos os comandos, use `lazydrive --help` e `lazydrive backup --help`.

## Testes

```bash
python -m unittest discover -s tests -q
```

Os testes de integração usam rclone, systemd e Strata simulados. A interface foi inspirada pelos menus contextuais do [LazyGit](https://github.com/jesseduffield/lazygit).

## Licença

[MIT](LICENSE)
