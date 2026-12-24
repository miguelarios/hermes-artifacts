
document.querySelectorAll('pre').forEach(p=>{const b=document.createElement('button');b.className='btn copy';b.textContent='Copy';
 b.onclick=()=>{const c=p.querySelector('code')||p;navigator.clipboard.writeText(c.innerText).then(()=>{b.textContent='Copied';setTimeout(()=>b.textContent='Copy',1200)})};p.appendChild(b)});
document.querySelectorAll('.stage').forEach(s=>s.addEventListener('click',()=>s.classList.toggle('zoom')));
document.querySelectorAll('[data-share]').forEach(b=>b.addEventListener('click',async()=>{const u=location.href.split('#')[0];
 if(navigator.share){try{await navigator.share({title:document.title,url:u})}catch(e){}}else{await navigator.clipboard.writeText(u);
 const t=b.querySelector('.t');if(t){t.textContent='Copied';setTimeout(()=>t.textContent='Copy link',1200)}}}));
