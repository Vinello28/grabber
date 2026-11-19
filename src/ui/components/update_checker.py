"""
Update Checker UI component.
Allows users to check for new GitHub Releases, view release notes,
and download the new application binary directly.
"""

from __future__ import annotations

from pathlib import Path

import streamlit as st

from src.core.updater import GitHubUpdater, ReleaseInfo, sanitize_asset_filename
from src.core.version import GITHUB_REPO, __version__


@st.fragment
def render_update_checker():
    """Render update checker widget inside the active sidebar container."""
    st.markdown("### 🔄 Aggiornamenti")
    repo_url = f"https://github.com/{GITHUB_REPO}"
    st.caption(f"Versione: **v{__version__}** • [GitHub]({repo_url})")

    check_clicked = st.button("Verifica Aggiornamenti", key="btn_check_updates", use_container_width=True)

    # Cache update check in session state to avoid spamming GitHub API
    if check_clicked:
        updater = GitHubUpdater()
        with st.status("Controllo GitHub Releases in corso...", expanded=True) as status:
            checked_rel = updater.check_for_updates()
            st.session_state["latest_release_info"] = checked_rel
            st.session_state["update_check_error"] = updater.last_error
            st.session_state["has_checked_updates"] = True

            if checked_rel and checked_rel.is_newer_than_current:
                status.update(label=f"Nuova versione {checked_rel.tag_name} trovata!", state="complete", expanded=True)
            elif checked_rel:
                status.update(label="Sei all'ultima versione disponibile!", state="complete", expanded=False)
            elif updater.last_error:
                status.update(label="Errore controllo aggiornamenti", state="error", expanded=False)
            else:
                status.update(label="Nessuna nuova release trovata", state="complete", expanded=False)

    cached_rel: ReleaseInfo | None = st.session_state.get("latest_release_info")
    last_err: str | None = st.session_state.get("update_check_error")
    has_checked = st.session_state.get("has_checked_updates", False)

    if has_checked:
        if cached_rel and cached_rel.is_newer_than_current:
            st.success(f"🎉 **Disponibile {cached_rel.tag_name}!**")

            with st.expander("📝 Note di Rilascio", expanded=False):
                st.markdown(cached_rel.release_notes)

            if cached_rel.html_url and cached_rel.html_url.startswith("https://"):
                st.link_button(
                    "🌐 Apri su GitHub",
                    cached_rel.html_url,
                    use_container_width=True,
                )

            if cached_rel.download_url:
                downloads_dir = (Path.home() / "Downloads").resolve()
                fallback_name = sanitize_asset_filename(f"Grabber-Update-{cached_rel.tag_name}.zip", "Grabber-Update.zip")
                safe_name = sanitize_asset_filename(cached_rel.asset_name, fallback_name)
                dest_path = (downloads_dir / safe_name).resolve()

                if not dest_path.is_relative_to(downloads_dir):
                    st.error("Nome file di aggiornamento non sicuro.")
                elif st.button(f"📥 Scarica {safe_name}", key="btn_dl_update", use_container_width=True):
                    updater = GitHubUpdater()
                    progress_bar = st.progress(0.0)
                    status_text = st.empty()

                    def dl_callback(frac: float, done_b: int, total_b: int) -> None:
                        progress_bar.progress(frac)
                        mb_done = done_b / (1024 * 1024)
                        if total_b > 0:
                            mb_tot = total_b / (1024 * 1024)
                            status_text.caption(f"{mb_done:.1f} MB / {mb_tot:.1f} MB")
                        else:
                            status_text.caption(f"{mb_done:.1f} MB scaricati")

                    try:
                        with st.spinner("Download del pacchetto in corso..."):
                            saved_file = updater.download_asset(
                                cached_rel.download_url,
                                str(dest_path),
                                progress_callback=dl_callback,
                            )
                        st.success(f"✅ Scaricato in: `{saved_file}`")
                    except Exception as e:
                        st.error(f"Errore download: {e}")
        elif cached_rel:
            st.info(f"✅ Stai usando la versione più recente (**v{__version__}**).")
        elif last_err:
            st.warning(f"⚠️ {last_err}")
        else:
            st.caption("ℹ️ Nessuna release pubblicata al momento.")

    st.divider()
