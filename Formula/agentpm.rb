class Agentpm < Formula
  include Language::Python::Virtualenv

  desc "Package manager, validator, and TUI browser for Agent Plugins and MCP servers"
  homepage "https://github.com/MariusPodlisnic/agentpm"
  url "https://github.com/MariusPodlisnic/agentpm/archive/refs/tags/v0.1.0.tar.gz"
  license "MIT"
  head "https://github.com/MariusPodlisnic/agentpm.git", branch: "main"

  depends_on "python@3.12"

  def install
    virtualenv_install_with_resources
  end

  test do
    assert_match "Package manager and validator for Agent Plugins", shell_output("#{bin}/agentpm --help")
  end
end
