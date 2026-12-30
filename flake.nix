{
  description = "testquest: tq finds tests that cannot fail, replays the faults they name, and keeps a ledger of what the suite catches";

  inputs.nixpkgs.url = "github:NixOS/nixpkgs/nixos-26.05";
  inputs.ast-grep = {
    url = "github:ast-grep/ast-grep/0.51.4";
    flake = false;
  };

  outputs = { self, nixpkgs, ast-grep }:
    let
      systems = [ "x86_64-linux" "aarch64-linux" "x86_64-darwin" "aarch64-darwin" ];
      forAllSystems = f: nixpkgs.lib.genAttrs systems (system: f nixpkgs.legacyPackages.${system});
      astGrep = pkgs: pkgs.ast-grep.overrideAttrs (old: rec {
        version = "0.51.4";
        src = ast-grep;
        cargoHash = "sha256-O97jE3GbRtG6tLRp1TAn+mc3KFfGsYu1C5l93iUPrOI=";
        # The 0.3.0 Dart crate contains a misspelled generated symbol. The CLI
        # compiles it; tq's Python binding leaves Dart out and uses the plain vendor tree.
        cargoDeps = pkgs.runCommand "ast-grep-${version}-vendor-dart-fix" {
          vendor = pkgs.rustPlatform.fetchCargoVendor {
            name = "ast-grep-${version}";
            inherit src;
            hash = cargoHash;
          };
        } ''
          cp -R "$vendor" "$out"
          chmod -R u+w "$out"
          parser="$out/source-registry-0/tree-sitter-dart-0.3.0/src/parser.c"
          test -f "$parser"
          # Some nixpkgs vendor trees already carry the corrected symbol.
          if grep -q sym_postfix_expressIon "$parser"; then
            substituteInPlace "$parser" --replace-fail sym_postfix_expressIon sym_postfix_expression
          fi
          ! grep -q sym_postfix_expressIon "$parser"
        '';
        meta = old.meta // {
          changelog = "https://github.com/ast-grep/ast-grep/releases/tag/0.51.4";
        };
      });
      # Grammars tq asks ast-grep for by name. A language missing here panics when tq
      # parses it. Dart is absent because tq only loads its own grammar for it.
      bundledGrammars = [ "c" "go" "java" "javascript" "kotlin" "python" "rust" "typescript" ];
      # Crates on tq's hot path. Fat LTO used to inline their small functions into the binding.
      inlinedCrates = [ "ast-grep-core" "ast-grep-dynamic" "ast-grep-language" "pyo3" "tree-sitter" ];
      # Other dependencies worth optimizing. The rest build at opt-level 0, which adds under
      # 0.5% to the instructions of a large lint.
      optimizedCrates = [
        "anyhow" "bit-set" "bit-vec" "dashmap" "hashbrown" "memchr" "pyo3-ffi" "pythonize" "serde"
        "tree-sitter-c" "tree-sitter-go" "tree-sitter-java" "tree-sitter-javascript"
        "tree-sitter-python" "tree-sitter-typescript"
      ];
      # Upstream compiles 28 grammars and links with fat LTO, which is most of a clean build.
      quickBuild = pkgs: old:
        let
          inherit (pkgs) lib;
          languageCrate = ''path = "crates/language", version = "0.51.4"'';
          features = lib.concatMapStringsSep ", " (name: ''"tree-sitter-${name}"'') bundledGrammars;
          crates = inlinedCrates ++ optimizedCrates ++ [ "ast-grep-config" ];
          profile = settings: crate: "\n[profile.release.package.${crate}]\n${settings}\n";
          inline = ''rustflags = ["-Zcross-crate-inline-threshold=always"]'';
          profiles = pkgs.writeText "ast-grep-py-profiles.toml" (lib.concatStrings (
            [ (profile "opt-level = 0" "\"*\"") (profile "opt-level = 0" "ast-grep-config") ]
            ++ map (profile "opt-level = 3\n${inline}") inlinedCrates
            ++ map (profile "opt-level = 3") optimizedCrates));
        in {
          cargoDeps = old.cargoDeps.vendor;
          postPatch = (old.postPatch or "") + ''
            substituteInPlace Cargo.toml --replace-fail \
              '${languageCrate}' '${languageCrate}, default-features = false, features = [${features}]'
            sed -i '1i cargo-features = ["profile-rustflags"]' Cargo.toml
            # Cargo only warns about a profile for a crate that no longer exists.
            for crate in ${toString crates}; do
              grep -qxF "name = \"$crate\"" Cargo.lock || { echo "Cargo.lock has no crate $crate"; exit 1; }
            done
            cat ${profiles} >> Cargo.toml
          '';
          env = (old.env or { }) // {
            CARGO_PROFILE_RELEASE_LTO = "false";
            # Per-crate rustflags and the inlining flag are unstable.
            RUSTC_BOOTSTRAP = "1";
          } // lib.optionalAttrs pkgs.stdenv.hostPlatform.isLinux {
            RUSTFLAGS = "-C link-arg=-fuse-ld=mold";
          };
          nativeBuildInputs = old.nativeBuildInputs
            ++ lib.optional pkgs.stdenv.hostPlatform.isLinux pkgs.mold;
        };
      pythonFor = pkgs: pkgs.python3.withPackages (ps: [
        ((ps.ast-grep-py.override { ast-grep = astGrep pkgs; }).overrideAttrs (quickBuild pkgs))
      ]);
      # Preserve the Dart tree shape consumed by the existing adapter.
      dartGrammar = pkgs: pkgs.tree-sitter.buildGrammar {
        language = "dart";
        version = "0.1.0";
        src = pkgs.fetchCrate {
          pname = "tree-sitter-dart";
          version = "0.1.0";
          hash = "sha256-sSkESm66S8OVy8QnIBZMN7eTco1nJSa3NgLd6eHCXxQ=";
        };
      };
      # Keep annotated function types and standalone soft-keyword calls readable together.
      kotlinGrammar = pkgs: pkgs.tree-sitter.buildGrammar {
        language = "kotlin";
        version = "0.3.8-unstable-2026-10-31";
        src = pkgs.fetchFromGitHub {
          owner = "fwcd";
          repo = "tree-sitter-kotlin";
          rev = "d6af96d2e23ef0a8ff5ab512864378cf08fba311";
          hash = "sha256-2tTfYl++2YheRTF5LP8vNKM2WSoW++q1GS+zBjX4tIw=";
        };
      };
      # The upstream grammar rejects a trailing comma in closure parameters (`|x,|`), which
      # Rust accepts. tq loads this patched copy through ast-grep's dynamic languages.
      rustGrammar = pkgs: pkgs.tree-sitter.buildGrammar {
        language = "rust";
        version = "${pkgs.tree-sitter-grammars.tree-sitter-rust.version}+tq";
        src = pkgs.tree-sitter-grammars.tree-sitter-rust.src;
        patches = [ ./nix/tree-sitter-rust-closure-trailing-comma.patch ];
        generate = true;
      };
    in
    {
      packages = forAllSystems (pkgs:
        let
          python = pythonFor pkgs;
          rust-grammar = rustGrammar pkgs;
          tq = pkgs.stdenvNoCC.mkDerivation {
            pname = "tq";
            version = "0.1.0";
            src = pkgs.lib.fileset.toSource {
              root = ./.;
              fileset = pkgs.lib.fileset.unions [ ./tq ./tq_rules ./props ./tests ];
            };
            nativeBuildInputs = [ pkgs.makeWrapper ];
            nativeCheckInputs = [ python pkgs.git pkgs.stdenv.cc ];
            doCheck = true;
            checkPhase = ''
              runHook preCheck
              export HOME=$TMPDIR
              export TQ_PYTHON314=${pkgs.python314}/bin/python3.14
              export TQ_DART_GRAMMAR=${dartGrammar pkgs}/parser
              export TQ_RUST_GRAMMAR=${rust-grammar}/parser
              export TQ_KOTLIN_GRAMMAR=${kotlinGrammar pkgs}/parser
              export TQ_TEST_UNPATCHED_RUST_GRAMMAR=${pkgs.tree-sitter-grammars.tree-sitter-rust}/parser
              git config --global user.name check
              git config --global user.email check@localhost
              python3 -I -m unittest discover -s tests
              runHook postCheck
            '';
            installPhase = ''
              runHook preInstall
              mkdir -p $out/share/testquest $out/bin
              cp -r tq tq_rules props $out/share/testquest/
              printf '%s\n' "${self.rev or self.dirtyRev or "unknown"}" > $out/share/testquest/revision
              makeWrapper ${python}/bin/python3 $out/bin/tq \
                --add-flags "-I $out/share/testquest/tq" \
                --set TQ_PYTHON314 ${pkgs.python314}/bin/python3.14 \
                --set TQ_DART_GRAMMAR ${dartGrammar pkgs}/parser \
                --set TQ_RUST_GRAMMAR ${rust-grammar}/parser \
                --set TQ_KOTLIN_GRAMMAR ${kotlinGrammar pkgs}/parser \
                --prefix PATH : ${pkgs.lib.makeBinPath [ pkgs.git ]}
              runHook postInstall
            '';
            meta = {
              description = "Find tests that cannot fail, replay the faults they name, and keep a test ledger";
              homepage = "https://github.com/mikenrafter/testquest";
              license = pkgs.lib.licenses.mit;
              mainProgram = "tq";
            };
          };
        in
        {
          inherit tq rust-grammar;
          ast-grep = astGrep pkgs;
          default = tq;
        });

      devShells = forAllSystems (pkgs: {
        default = pkgs.mkShell {
          packages = [ (pythonFor pkgs) (astGrep pkgs) pkgs.git ];
          TQ_PYTHON314 = "${pkgs.python314}/bin/python3.14";
          TQ_DART_GRAMMAR = "${dartGrammar pkgs}/parser";
          TQ_RUST_GRAMMAR = "${rustGrammar pkgs}/parser";
          TQ_KOTLIN_GRAMMAR = "${kotlinGrammar pkgs}/parser";
        };
      });
    };
}
