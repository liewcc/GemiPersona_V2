// Sidebar Account Status panel, shared by Account Health and Setup.
// Needs api.js and a #accountStatusList element on the page.
async function updateAccountStatusPanel() {
    try {
        const [config, statusResp] = await Promise.all([
            api.getConfig().catch(() => ({})),
            api.getProfilesStatus().catch(() => ({ profiles: [] }))
        ]);
        const profiles = statusResp.profiles || [];
        const activeProfile = config.active_profile;
        const activeUser = config.active_user;
        const bypassed = Array.isArray(config.bypassed_profiles) ? config.bypassed_profiles : [];
        const container = document.getElementById('accountStatusList');
        if (!container) return;

        container.innerHTML = '';
        if (profiles.length === 0) {
            container.innerHTML = '<span style="font-size:11px; color:var(--text-muted);">No profiles found</span>';
            return;
        }

        const hasActiveProfileMatch = profiles.some(p => p.dir === activeProfile);

        profiles.forEach(p => {
            const dir = p.dir || '';
            const email = p.email || '';
            const name = p.name || '';
            const isActive = hasActiveProfileMatch ? (dir === activeProfile) : (email === activeUser);
            const isBypassed = bypassed.includes(dir);

            const card = document.createElement('div');
            card.className = 'account-card' + (isActive ? ' is-active' : '') + (isBypassed ? ' is-bypassed' : '');

            const nameEl = document.createElement('div');
            nameEl.className = 'acct-name';
            nameEl.textContent = email || name || dir;
            card.appendChild(nameEl);

            const metaEl = document.createElement('div');
            metaEl.className = 'acct-meta';
            metaEl.textContent = isActive ? 'ACTIVE' : name || dir;
            card.appendChild(metaEl);

            const bypassBtn = document.createElement('button');
            bypassBtn.className = 'acct-bypass';
            bypassBtn.textContent = isBypassed ? '🚫' : '✅';
            bypassBtn.title = isBypassed ? 'Account bypassed. Click to re-enable in rotation.' : 'Account active. Click to bypass from rotation.';
            bypassBtn.addEventListener('click', async (e) => {
                e.stopPropagation();
                const newList = isBypassed 
                    ? bypassed.filter(d => d !== dir) 
                    : [...bypassed, dir];

                // Bypass All Guard: Ensure at least one account remains active in automation rotation
                if (profiles.length > 0 && profiles.every(p => newList.includes(p.dir || ''))) {
                    bypassBtn.title = 'Cannot bypass all accounts. At least one account must remain active.';
                    return;
                }

                await api.saveConfig({ bypassed_profiles: newList });
                await updateAccountStatusPanel();
            });
            card.appendChild(bypassBtn);

            container.appendChild(card);
        });
    } catch (err) {
        console.error("Failed to update account status panel:", err);
    }
}

